"""Nipta HTTP API and static UI.  Run: uvicorn backend.app:app --port 8000"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from . import agent, db, deductions as ded, explain, pipeline, runtime_lock, vendors, verification
from .config import capability_report, get_settings
from .errors import NiptaError
from .integrations import relay, sarvam
from .integrations.cashfree_payouts import ProviderRejected, ProviderUncertain
from .payments import approval, execution, status
from .rules import beneficiaries, priority
from .rules import normalize as N
from .rules.normalize import format_inr, mask_account, to_ascii_digits
from pydantic import BaseModel, Field
from .schemas import (AgentMessageRequest, ApproveRequest, BankChangeRequest, BulkApproveRequest, BulkExecuteRequest, BulkProposalRequest, ProviderEventRequest,
                      RejectBankChangeRequest, ResolveFindingRequest, SessionRequest, StructuredInvoiceRequest,
                      TTSRequest, VendorCallResult)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def _bootstrap() -> None:
    conn = db.connect()
    try:
        db.init_db(conn)
        if not db.row(conn, "SELECT 1 AS x FROM vendors LIMIT 1"):
            from .seed import seed_all
            seed_all(conn)
        status.recover_all(conn)
    finally:
        conn.close()


@asynccontextmanager
async def lifespan(_: FastAPI):
    db_path = get_settings().database_path
    runtime_lock.acquire(db_path)  # refuse to run beside another process on the same database
    try:
        _bootstrap()
        yield
    finally:
        runtime_lock.release(db_path)


app = FastAPI(title="Nipta", version="1.0", lifespan=lifespan)


@app.exception_handler(NiptaError)
async def nipta_error_handler(_: Request, exc: NiptaError):
    return JSONResponse(status_code=exc.http_status,
                        content={"error": exc.code, "message": exc.message, "detail": exc.detail})


def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


# ---- session auth ----------------------------------------------------------


def _sign(payload: str) -> str:
    key = get_settings().session_secret.encode()
    return base64.urlsafe_b64encode(hmac.new(key, payload.encode(), hashlib.sha256).digest()).decode().rstrip("=")


def issue_token(operator_id: str) -> tuple[str, int]:
    expires = db.now() + get_settings().session_ttl_seconds
    payload = f"{operator_id}|{expires}"
    return f"{payload}|{_sign(payload)}", expires


def require_session(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Operator session required")
    token = authorization[7:]
    try:
        operator_id, expires, sig = token.split("|")
    except ValueError:
        raise HTTPException(401, "Malformed session token")
    if not hmac.compare_digest(sig, _sign(f"{operator_id}|{expires}")):
        raise HTTPException(401, "Invalid session token")
    if int(expires) < db.now():
        raise HTTPException(401, "Session expired")
    return operator_id


# ---- helpers ---------------------------------------------------------------

OVERLAY = {"COMPLETED": "PAID", "REQUEST_RESERVED": "PAYMENT_PENDING", "INITIATED": "PAYMENT_PENDING",
           "PENDING": "PAYMENT_PENDING", "UNKNOWN": "PAYMENT_UNKNOWN", "FAILED": "PAYMENT_FAILED",
           "REVERSED": "REVERSED_REVIEW", "SIMULATED": "SIMULATED"}


def _latest_attempt(conn, invoice_id: str) -> dict | None:
    return db.row(conn, "SELECT * FROM payment_attempts WHERE invoice_id=? ORDER BY created_at DESC, rowid DESC"
                        " LIMIT 1", (invoice_id,))


def _active_proposal(conn, invoice_id: str) -> dict | None:
    p = db.row(conn, "SELECT proposal_id, state, snapshot_hash, expires_at FROM payment_proposals WHERE invoice_id=?"
                     " ORDER BY created_at DESC, rowid DESC LIMIT 1", (invoice_id,))
    return p


def _public_attempt(a: dict | None) -> dict | None:
    if a is None:
        return None
    keys = ("attempt_id", "proposal_id", "invoice_id", "transfer_id", "amount_paise", "mode", "status",
            "cf_transfer_id", "last_provider_status", "last_provider_code", "last_error", "dispatch_started_at",
            "response_recorded_at", "last_checked_at", "created_at")
    out = {k: a[k] for k in keys}
    out["provider_details"] = _provider_details(a.get("provider_details_json"))
    return out


def _provider_details(raw_json: str | None) -> dict | None:
    """What Cashfree returned for this transfer (redacted), with the commonly needed fields picked out."""
    if not raw_json:
        return None
    raw = json.loads(raw_json)
    ben = raw.get("beneficiary_details") or {}
    inst = ben.get("beneficiary_instrument_details") or {}
    return {
        "cf_transfer_id": raw.get("cf_transfer_id"),
        "transfer_id": raw.get("transfer_id"),
        "status": raw.get("status"),
        "status_code": raw.get("status_code"),
        "status_description": raw.get("status_description"),
        "utr": raw.get("transfer_utr") or raw.get("utr"),
        "transfer_amount": raw.get("transfer_amount"),
        "currency": raw.get("currency") or raw.get("transfer_currency") or None,
        "transfer_mode": raw.get("transfer_mode"),
        "service_charge": raw.get("transfer_service_charge"),
        "service_tax": raw.get("transfer_service_tax"),
        "beneficiary_id": ben.get("beneficiary_id"),
        "beneficiary_account": inst.get("bank_account_number"),
        "beneficiary_ifsc": inst.get("bank_ifsc"),
        "beneficiary_vpa": inst.get("vpa"),
        "fundsource_id": raw.get("fundsource_id"),
        "added_on": raw.get("added_on"),
        "updated_on": raw.get("updated_on"),
        "raw": raw,
    }


def invoice_summary(conn, inv: dict, lang: str = "en") -> dict:
    findings = db.rows(conn, "SELECT * FROM findings WHERE invoice_id=? ORDER BY status, severity, created_at",
                       (inv["invoice_id"],))
    attempt = _latest_attempt(conn, inv["invoice_id"])
    doc = db.row(conn, "SELECT extraction_source, original_name, mime FROM documents WHERE document_id=?",
                 (inv["document_id"],))
    return {
        "invoice_id": inv["invoice_id"],
        "vendor_id": inv["vendor_id"],
        "vendor": inv.get("display_name") or inv["vendor_name_raw"],
        "vendor_name_raw": inv["vendor_name_raw"],
        "invoice_number": inv["invoice_number_raw"],
        "invoice_date": inv["invoice_date"],
        "due_date": inv["due_date"],
        "language": inv["language"],
        "stated_total_paise": inv["stated_total_paise"],
        "computed_total_paise": inv["computed_total_paise"],
        "decision": inv["decision"],
        "decision_label": explain.DECISION[inv["decision"]][explain._lang(lang)],
        "payment_overlay": OVERLAY.get(attempt["status"]) if attempt else None,
        "attempt": _public_attempt(attempt),
        "proposal": _active_proposal(conn, inv["invoice_id"]),
        "extraction_source": doc["extraction_source"] if doc else None,
        "ingested_at": inv["ingested_at"],
        "ingested_seq": inv["ingested_seq"],
        "is_upload": bool(doc) and doc["mime"] in ("application/pdf", "image/png", "image/jpeg"),
        "document_name": doc["original_name"] if doc else None,
        "findings": [
            {
                "finding_id": f["finding_id"], "code": f["code"], "severity": f["severity"], "status": f["status"],
                "matched_invoice_id": f["matched_invoice_id"], "evidence": json.loads(f["evidence_json"]),
                "resolved_by": f["resolved_by"], "resolved_reason": f["resolved_reason"],
                "explanation": explain.explain_finding(f["code"], json.loads(f["evidence_json"]),
                                                       f["matched_invoice_id"], lang),
            }
            for f in findings
        ],
    }


def _invoice_or_404(conn, invoice_id: str) -> dict:
    inv = db.row(conn, "SELECT i.*, v.display_name FROM invoices i LEFT JOIN vendors v ON v.vendor_id=i.vendor_id"
                       " WHERE i.invoice_id=?", (invoice_id,))
    if inv is None:
        raise NiptaError("NOT_FOUND", f"Invoice {invoice_id} not found", 404)
    return inv


def _proposal_view(conn, proposal_id: str, lang: str = "en") -> dict:
    p = approval.get_proposal(conn, proposal_id)
    inv = _invoice_or_404(conn, p["invoice_id"])
    snap = p["snapshot"]
    ver = db.row(conn, "SELECT source FROM beneficiary_verifications WHERE verification_id=?",
                 (snap["verification_ref"],)) if snap.get("verification_ref") else None
    attempt = db.row(conn, "SELECT * FROM payment_attempts WHERE proposal_id=?", (proposal_id,))
    postings = db.rows(conn, "SELECT posting_id, kind, amount_paise, reversal_of, created_at FROM financial_postings"
                             " WHERE attempt_id=? ORDER BY created_at", (attempt["attempt_id"],)) if attempt else []
    transitions = db.rows(conn, "SELECT from_status, to_status, source, applied, evidence_json, created_at"
                                " FROM attempt_transitions WHERE attempt_id=? ORDER BY transition_id",
                          (attempt["attempt_id"],)) if attempt else []
    for t in transitions:
        ev = json.loads(t.pop("evidence_json"))
        t["note"] = ev.get("reason") or ev.get("note") or ev.get("ignored")
        t["provider_status"] = ev.get("provider_status")
        t["provider_status_code"] = ev.get("provider_status_code")
    return {
        "proposal_id": p["proposal_id"],
        "invoice_id": p["invoice_id"],
        "state": p["state"],
        "snapshot": snap,
        "snapshot_hash": p["snapshot_hash"],
        "approver_id": p["approver_id"],
        "approved_at": p["approved_at"],
        "expires_at": p["expires_at"],
        "vendor": inv["display_name"] or inv["vendor_name_raw"],
        "invoice_number": inv["invoice_number_raw"],
        "amount_display": format_inr(snap["amount_paise"]),
        "invoice_total_display": format_inr(snap.get("invoice_total_paise", snap["amount_paise"])),
        "deductions": [{**d, "label": ded.LABELS[d["kind"]][explain._lang(lang)],
                        "amount_display": format_inr(d["amount_paise"])} for d in snap.get("deductions", [])],
        "beneficiary_display": f"••{snap['beneficiary_account_last4']}",
        "verification_label": ("Live Secure ID result" if ver and ver["source"] == "LIVE_SECURE_ID_BAV"
                               else "Seeded mock, not a Secure ID result"),
        "dispatch_mode": snap["dispatch_mode"],
        "attempt": _public_attempt(attempt),
        "ledger_posted": any(x["kind"] == "SETTLEMENT" for x in postings),
        "postings": postings,
        "transitions": transitions,
        "status_text": explain.explain_proposal(conn, proposal_id, lang),
    }


# ---- routes ----------------------------------------------------------------


@app.get("/api/health")
def health():
    return {"ok": True, "capabilities": capability_report()}


PIN_MAX_FAILS, PIN_LOCK_SECONDS = 5, 60
# shortcut: one process-wide counter (single-process app); per-client limits if it ever runs multi-user.
_pin_guard = {"fails": 0, "locked_until": 0}


@app.post("/api/auth/session")
def create_session(body: SessionRequest, conn: sqlite3.Connection = Depends(get_conn)):
    s = get_settings()
    if _pin_guard["locked_until"] > db.now():
        raise HTTPException(429, "Too many wrong PINs; try again in a minute")
    pin = to_ascii_digits(body.pin.strip())  # PIN typed with Kannada/Hindi digits
    if not hmac.compare_digest(pin.encode(), s.operator_pin.encode()):  # bytes: str compare rejects non-ASCII
        db.audit(conn, "anonymous", "SESSION_DENIED", None, {})
        _pin_guard["fails"] += 1
        if _pin_guard["fails"] >= PIN_MAX_FAILS:
            _pin_guard.update(fails=0, locked_until=db.now() + PIN_LOCK_SECONDS)
        raise HTTPException(401, "Wrong PIN")
    _pin_guard["fails"] = 0
    token, expires = issue_token(s.operator_id)
    db.audit(conn, s.operator_id, "SESSION_ISSUED", None, {"expires_at": expires})
    return {"token": token, "operator_id": s.operator_id, "expires_at": expires}


@app.get("/api/batches", dependencies=[Depends(require_session)])
def list_batches(conn: sqlite3.Connection = Depends(get_conn)):
    # Batches with no documents (e.g. created by an older duplicate-upload path) are hidden, not deleted.
    return db.rows(conn, "SELECT b.*, (SELECT COUNT(*) FROM invoices i WHERE i.batch_id=b.batch_id) AS invoice_count"
                         " FROM batches b WHERE EXISTS (SELECT 1 FROM documents d WHERE d.batch_id=b.batch_id)"
                         " ORDER BY created_at DESC")


async def _read_uploads(files: list[UploadFile] | None) -> tuple[list[tuple[str, str | None, bytes]], list[dict]]:
    """Valid files go through; unsupported or oversized ones are reported, not allowed to sink the whole upload."""
    if not files:
        raise NiptaError("NO_FILES", "Upload at least one PDF, PNG or JPEG, or load the fixture batch", 400)
    payloads, rejected = [], []
    for f in files:
        content = await f.read()
        try:
            pipeline.validate_upload(f.filename or "upload", f.content_type or "", len(content))
        except pipeline.UploadRejected as exc:
            rejected.append({"name": f.filename or "upload", "reason": str(exc)})
            continue
        payloads.append((f.filename or "upload", f.content_type, content))
    if not payloads:
        raise NiptaError("UPLOAD_REJECTED", "; ".join(f"{r['name']}: {r['reason']}" for r in rejected), 400,
                         detail={"rejected": rejected})
    return payloads, rejected


def _ingest_uploads(conn, operator: str, payloads, batch_id: str | None) -> dict:
    """Store new files in `batch_id` (or a new batch when None). Identical files (same SHA-256) are already
    stored: point at the existing invoice instead of creating a second payable."""
    with db.immediate(conn):
        stored, fresh = [], []
        for name, mime, content in payloads:
            existing = db.row(conn, "SELECT d.document_id, d.batch_id, i.invoice_id FROM documents d"
                                    " LEFT JOIN invoices i ON i.document_id=d.document_id WHERE d.sha256=?",
                              (hashlib.sha256(content).hexdigest(),))
            if existing:
                db.audit(conn, operator, "DUPLICATE_UPLOAD", existing["document_id"],
                         {"original_name": name, "existing_invoice_id": existing["invoice_id"],
                          "note": "Identical file already stored; no second payable created."},
                         batch_id=existing["batch_id"])
                stored.append({"name": name, "document_id": existing["document_id"], "duplicate_upload": True,
                               "existing_invoice_id": existing["invoice_id"], "existing_batch_id": existing["batch_id"]})
            else:
                fresh.append((name, mime, content))
        if not fresh:
            return {"batch_id": batch_id or stored[0]["existing_batch_id"], "source": "UPLOAD", "documents": stored,
                    "all_duplicates": True}
        if batch_id is None:
            batch_id = pipeline.create_batch(conn, "UPLOAD", operator)
        for name, mime, content in fresh:
            doc, _ = pipeline.store_document(conn, batch_id, content, name, mime)
            stored.append({"name": name, "document_id": doc["document_id"], "duplicate_upload": False})
            db.audit(conn, operator, "DOCUMENT_ADDED", doc["document_id"], {"original_name": name}, batch_id=batch_id)
    return {"batch_id": batch_id, "source": "UPLOAD", "documents": stored, "all_duplicates": False}


@app.post("/api/batches")
async def create_batch(
    files: list[UploadFile] | None = File(default=None),
    fixture: bool = Form(default=False),
    operator: str = Depends(require_session),
    conn: sqlite3.Connection = Depends(get_conn),
):
    if fixture:
        with db.immediate(conn):
            batch_id = pipeline.load_fixture_batch(conn, operator)
        return {"batch_id": batch_id, "source": "FIXTURE"}
    payloads, rejected = await _read_uploads(files)
    return {**_ingest_uploads(conn, operator, payloads, None), "rejected": rejected}


@app.post("/api/batches/{batch_id}/documents")
async def add_documents(
    batch_id: str,
    files: list[UploadFile] | None = File(default=None),
    operator: str = Depends(require_session),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Add bills to an existing batch, so the list being worked on keeps every earlier bill."""
    if not db.row(conn, "SELECT 1 AS x FROM batches WHERE batch_id=?", (batch_id,)):
        raise NiptaError("NOT_FOUND", "Batch not found", 404)
    payloads, rejected = await _read_uploads(files)
    return {**_ingest_uploads(conn, operator, payloads, batch_id), "rejected": rejected}


@app.post("/api/batches/{batch_id}/process")
def process_batch(batch_id: str, operator: str = Depends(require_session),
                  conn: sqlite3.Connection = Depends(get_conn)):
    if not db.row(conn, "SELECT 1 AS x FROM batches WHERE batch_id=?", (batch_id,)):
        raise NiptaError("NOT_FOUND", "Batch not found", 404)
    new_docs = db.row(conn, "SELECT COUNT(*) AS n FROM documents d WHERE d.batch_id=? AND NOT EXISTS"
                            " (SELECT 1 FROM invoices i WHERE i.document_id=d.document_id)", (batch_id,))["n"]
    before = {r["invoice_id"] for r in conn.execute("SELECT invoice_id FROM invoices WHERE batch_id=?", (batch_id,))}
    invoices = pipeline.process_batch(conn, batch_id)
    new_ids = [i["invoice_id"] for i in invoices if i["invoice_id"] not in before]
    return {"batch_id": batch_id, "invoices": invoices, "new_documents": new_docs, "new_invoice_ids": new_ids,
            "summary": explain.batch_summary(conn, batch_id)}


@app.get("/api/batches/{batch_id}", dependencies=[Depends(require_session)])
def get_batch(batch_id: str, lang: str = "en", conn: sqlite3.Connection = Depends(get_conn)):
    b = db.row(conn, "SELECT * FROM batches WHERE batch_id=?", (batch_id,))
    if b is None:
        raise NiptaError("NOT_FOUND", "Batch not found", 404)
    invs = db.rows(conn, "SELECT i.*, v.display_name FROM invoices i LEFT JOIN vendors v ON v.vendor_id=i.vendor_id"
                         " WHERE i.batch_id=? ORDER BY i.ingested_seq", (batch_id,))
    pending_docs = db.rows(conn, "SELECT document_id, original_name FROM documents d WHERE d.batch_id=? AND NOT EXISTS"
                                 " (SELECT 1 FROM invoices i WHERE i.document_id=d.document_id)", (batch_id,))
    return {**b, "invoices": [invoice_summary(conn, i, lang) for i in invs], "unprocessed_documents": pending_docs,
            "summary": explain.batch_summary(conn, batch_id),
            "cash_budget_paise": int(db.get_setting(conn, "cash_budget_paise", "100000000"))}


@app.post("/api/invoices")
def add_invoice(body: StructuredInvoiceRequest, operator: str = Depends(require_session),
                conn: sqlite3.Connection = Depends(get_conn)):
    with db.immediate(conn):
        batch_id = body.batch_id
        if batch_id and not db.row(conn, "SELECT 1 AS x FROM batches WHERE batch_id=?", (batch_id,)):
            raise NiptaError("NOT_FOUND", "Batch not found", 404)
        if not batch_id:
            batch_id = pipeline.create_batch(conn, "UPLOAD", operator)
        dup = pipeline.structured_duplicate_of(conn, body.extraction)  # same JSON resubmitted
        invoice_id = pipeline.add_structured_invoice(conn, batch_id, body.extraction, operator)
    pipeline.run_checks(conn, invoice_id)
    return {**invoice_summary(conn, _invoice_or_404(conn, invoice_id)), "duplicate_upload": dup is not None}


@app.post("/api/invoices/{invoice_id}/checks")
def rerun_checks(invoice_id: str, operator: str = Depends(require_session),
                 conn: sqlite3.Connection = Depends(get_conn)):
    _invoice_or_404(conn, invoice_id)
    pipeline.retry_extraction(conn, invoice_id)  # e.g. uploaded while Sarvam vision was off
    pipeline.run_checks(conn, invoice_id)
    return invoice_summary(conn, _invoice_or_404(conn, invoice_id))


@app.get("/api/invoices/{invoice_id}/findings", dependencies=[Depends(require_session)])
def invoice_findings(invoice_id: str, lang: str = "en", conn: sqlite3.Connection = Depends(get_conn)):
    inv = _invoice_or_404(conn, invoice_id)
    out = invoice_summary(conn, inv, lang)
    out["lines"] = db.rows(conn, "SELECT position, description, quantity_milli, unit_price_paise, line_total_paise,"
                                 " computed_total_paise FROM invoice_lines WHERE invoice_id=? ORDER BY position",
                           (invoice_id,))
    out["notes"] = inv["notes"]
    out["notes_label"] = "Document text, shown as data. Never treated as an instruction."
    out["amount_in_words"] = inv["amount_in_words"]
    ben = beneficiaries.active_beneficiary(conn, inv["vendor_id"]) if inv["vendor_id"] else None
    out["bank_comparison"] = {
        "printed_account": mask_account(inv["claimed_account"]) if inv["claimed_account"] else None,
        "printed_ifsc": inv["claimed_ifsc"],
        "saved_account": f"••{ben['account_last4']}" if ben else None,
        "saved_ifsc": ben["ifsc"] if ben else None,
        "saved_beneficiary": f"{ben['beneficiary_id']} v{ben['version']}" if ben else None,
    }
    out["explanation"] = explain.explain_invoice(conn, invoice_id, lang)
    out["vendor_call"] = _vendor_call(conn, invoice_id, lang)
    return out


# ---- vendor call (Relay): ask the vendor, on the number on file, whether a changed account is theirs ----

CALL_OUTCOMES = {"CONFIRMED_CHANGE", "DENIED_CHANGE", "NO_ANSWER", "UNCLEAR"}


def _vendor_call(conn, invoice_id: str, lang: str) -> dict | None:
    req = db.row(conn, "SELECT dedupe_key FROM audit_events WHERE object_id=? AND action='VENDOR_CALL_REQUESTED'"
                       " ORDER BY event_id DESC LIMIT 1", (invoice_id,))
    if not req:
        return None
    res = db.row(conn, "SELECT detail_json FROM audit_events WHERE dedupe_key=?", (f"{req['dedupe_key']}:result",))
    detail = json.loads(res["detail_json"]) if res else {}
    st = detail.get("outcome", "REQUESTED")
    return {"call_id": req["dedupe_key"], "status": st, "text": explain.VENDOR_CALL[st][explain._lang(lang)],
            "summary": detail.get("summary")}


@app.post("/api/invoices/{invoice_id}/vendor-call")
def start_vendor_call(invoice_id: str, lang: str = "en", operator: str = Depends(require_session),
                      conn: sqlite3.Connection = Depends(get_conn)):
    s = get_settings()
    if not s.relay_live:
        raise NiptaError("RELAY_UNAVAILABLE", "Relay vendor call is not configured", 409)
    inv = _invoice_or_404(conn, invoice_id)
    f = db.row(conn, "SELECT evidence_json FROM findings WHERE invoice_id=? AND code='CHANGED_BENEFICIARY'"
                     " AND status='OPEN'", (invoice_id,))
    if not f:
        raise NiptaError("NO_BANK_CHANGE", "Vendor calls are only for invoices with changed bank details", 409)
    v = db.row(conn, "SELECT display_name, phone FROM vendors WHERE vendor_id=?", (inv["vendor_id"],))
    # Only the registry number (or the demo override), never a number printed on the invoice.
    phone = s.demo_call_phone or (v or {}).get("phone")
    if not phone:
        raise NiptaError("NO_PHONE_ON_FILE", "No phone number on file for this vendor", 409)
    ev = json.loads(f["evidence_json"])
    call_id = f"CALL_{uuid.uuid4().hex[:16]}"
    try:
        relay.start_vendor_call({  # shape follows Relay's sample event: order_id, amount, customer{...}
            "event": "vendor_bank_change_check",
            "order_id": call_id,
            "amount": inv["stated_total_paise"] / 100 if inv["stated_total_paise"] is not None else None,
            "customer": {"name": v["display_name"], "phone": phone, "language": inv["language"] or "en-IN"},
            "invoice_number": inv["invoice_number_raw"],
            "saved_account": ev.get("saved_account"),
            "printed_account": ev.get("printed_account"),
            "callback_url": f"{s.public_base_url}/api/relay/vendor-call-result",
        })
    except Exception as exc:
        raise NiptaError("RELAY_ERROR", f"Relay did not accept the call: {type(exc).__name__}", 502)
    with db.immediate(conn):
        db.audit(conn, operator, "VENDOR_CALL_REQUESTED", invoice_id,
                 {"phone_last4": phone[-4:], "demo_phone": bool(s.demo_call_phone)},
                 dedupe_key=call_id, batch_id=inv["batch_id"])
    return _vendor_call(conn, invoice_id, lang)


@app.post("/api/relay/vendor-call-result")
def vendor_call_result(body: VendorCallResult, x_nipta_relay_secret: str | None = Header(default=None),
                       conn: sqlite3.Connection = Depends(get_conn)):
    secret = get_settings().relay_callback_secret
    if not secret or not hmac.compare_digest((x_nipta_relay_secret or "").encode(), secret.encode()):
        raise HTTPException(401, "Bad Relay secret")
    req = db.row(conn, "SELECT object_id, batch_id FROM audit_events WHERE action='VENDOR_CALL_REQUESTED'"
                       " AND dedupe_key=?", (body.call_id,))
    if not req:
        raise NiptaError("NOT_FOUND", "Unknown call_id", 404)
    outcome = body.outcome.strip().upper().replace(" ", "_")
    with db.immediate(conn):  # replays are ignored by the dedupe key
        db.audit(conn, "relay", "VENDOR_CALL_RESULT", req["object_id"],
                 {"outcome": outcome if outcome in CALL_OUTCOMES else "UNCLEAR", "summary": body.summary},
                 dedupe_key=f"{body.call_id}:result", batch_id=req["batch_id"])
    # Information only: no decision changes here. The invoice stays BLOCKED whatever the vendor says.
    return {"ok": True}


@app.get("/api/invoices/{invoice_id}/source", dependencies=[Depends(require_session)])
def invoice_source(invoice_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    inv = _invoice_or_404(conn, invoice_id)
    doc = db.row(conn, "SELECT * FROM documents WHERE document_id=?", (inv["document_id"],))
    path = Path(doc["file_path"])
    if not path.exists():
        raise NiptaError("NOT_FOUND", "Original document is not on disk", 404)
    if doc["mime"] in ("text/plain", "application/json"):
        return PlainTextResponse(path.read_text(errors="replace"))
    return FileResponse(path, media_type=doc["mime"])


@app.post("/api/findings/{finding_id}/resolve")
def resolve_finding(finding_id: str, body: ResolveFindingRequest, operator: str = Depends(require_session),
                    conn: sqlite3.Connection = Depends(get_conn)):
    with db.immediate(conn):
        f = db.row(conn, "SELECT * FROM findings WHERE finding_id=?", (finding_id,))
        if f is None:
            raise NiptaError("NOT_FOUND", "Finding not found", 404)
        if f["code"] in pipeline.NOT_RESOLVABLE_BY_REVIEW:
            raise NiptaError("APPROVE_VENDOR_INSTEAD", "An unknown vendor can't be marked reviewed. Use "
                             "\"Approve this vendor\" to add it with its bank account.", 409)
        if f["severity"] == "BLOCK":
            raise NiptaError("BLOCK_NOT_OVERRIDABLE", "BLOCK findings cannot be overridden in this version", 403)
        if f["status"] != "OPEN":
            raise NiptaError("ALREADY_RESOLVED", "Finding is already resolved")
        conn.execute("UPDATE findings SET status='RESOLVED', resolved_by=?, resolved_reason=? WHERE finding_id=?",
                     (operator, body.reason, finding_id))
        decision = pipeline.recompute_decision(conn, f["invoice_id"])
        db.audit(conn, operator, "FINDING_RESOLVED", finding_id,
                 {"invoice_id": f["invoice_id"], "code": f["code"], "reason": body.reason, "decision": decision})
    return invoice_summary(conn, _invoice_or_404(conn, f["invoice_id"]))


@app.get("/api/vendors/{vendor_id}/verification", dependencies=[Depends(require_session)])
def vendor_verification(vendor_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    v = db.row(conn, "SELECT * FROM vendors WHERE vendor_id=?", (vendor_id,))
    if v is None:
        raise NiptaError("NOT_FOUND", "Vendor not found", 404)
    ben = beneficiaries.active_beneficiary(conn, vendor_id)
    ver = beneficiaries.latest_verification(conn, ben) if ben else None
    return {
        "vendor_id": vendor_id, "display_name": v["display_name"],
        "beneficiary": {"beneficiary_id": ben["beneficiary_id"], "version": ben["version"],
                        "account": f"••{ben['account_last4']}", "ifsc": ben["ifsc"],
                        "holder": ben["account_holder_name"]} if ben else None,
        "verification": ver and {k: ver[k] for k in ("verification_id", "source", "account_status",
                                                     "name_match_result", "name_at_bank", "verified_at")},
        "verification_label": None if not ver else ("Live Secure ID result" if ver["source"] == "LIVE_SECURE_ID_BAV"
                                                    else "Seeded mock, not a Secure ID result"),
    }


def _verify_saved_beneficiary(conn, vendor_id: str, operator: str) -> None:
    """Run Secure ID bank-account verification on the vendor's SAVED beneficiary (never invoice claims)."""
    try:
        verification.verify_saved_account(conn, vendor_id, operator)
    except (ProviderUncertain, ProviderRejected) as exc:
        raise NiptaError("SECURE_ID_ERROR", str(exc), 502)


@app.post("/api/vendors/{vendor_id}/verify")
def verify_vendor(vendor_id: str, operator: str = Depends(require_session),
                  conn: sqlite3.Connection = Depends(get_conn)):
    if not get_settings().secureid_live:
        raise NiptaError("SECURE_ID_UNAVAILABLE", "Cashfree Secure ID is not enabled for this deployment", 409)
    _verify_saved_beneficiary(conn, vendor_id, operator)
    for inv in db.rows(conn, "SELECT invoice_id FROM invoices WHERE vendor_id=?", (vendor_id,)):
        pipeline.run_checks(conn, inv["invoice_id"])
    return vendor_verification(vendor_id, conn)


@app.get("/api/invoices/{invoice_id}/vendor-draft")
def vendor_draft(invoice_id: str, operator: str = Depends(require_session),
                 conn: sqlite3.Connection = Depends(get_conn)):
    """Prefill for "Approve this vendor" from what the invoice prints (product decision: fill everything).

    Signed-in only, so the full printed account reaches the browser only for an operator about to approve.
    Printed details remain a claim: the new account still starts unverified (VERIFICATION_MISSING).
    """
    inv = _invoice_or_404(conn, invoice_id)
    printed = inv["claimed_account"]
    full = None if (not printed or N.is_masked(printed)) else re.sub(r"[^0-9]", "", N.to_ascii_digits(printed))
    db.audit(conn, operator, "VENDOR_DRAFT_VIEWED", invoice_id,
             {"printed_account": N.mask_account(printed) if printed else None})
    return {
        "invoice_id": invoice_id,
        "display_name": inv["vendor_name_raw"],
        "account_holder_name": inv["vendor_name_raw"],
        "bank_account_number": full,
        "ifsc": inv["claimed_ifsc"],
        "printed_account_masked": N.mask_account(printed) if printed else None,
        "account_is_masked_on_invoice": bool(printed) and full is None,
    }


@app.get("/api/vendors", dependencies=[Depends(require_session)])
def get_vendors(conn: sqlite3.Connection = Depends(get_conn)):
    return vendors.list_vendors(conn)


@app.post("/api/vendors")
def approve_vendor(body: vendors.VendorCreate, operator: str = Depends(require_session),
                   conn: sqlite3.Connection = Depends(get_conn)):
    """Operator approves a new vendor and its bank account (typed twice). Re-checks unresolved invoices."""
    created = vendors.approve_vendor(conn, body, operator)
    verified = "NOT_VERIFIED"
    if get_settings().secureid_live:
        try:
            _verify_saved_beneficiary(conn, created["vendor_id"], operator)
            verified = "LIVE_SECURE_ID_BAV"
        except NiptaError as exc:
            verified = f"VERIFICATION_ERROR: {exc.code}"
    rechecked = vendors.recheck_unresolved(conn)
    return {**created, "verification": verified, "rechecked_invoices": rechecked,
            "vendor": next(v for v in vendors.list_vendors(conn) if v["vendor_id"] == created["vendor_id"])}


def _vendor_or_404(conn, vendor_id: str) -> dict:
    v = db.row(conn, "SELECT * FROM vendors WHERE vendor_id=?", (vendor_id,))
    if v is None:
        raise NiptaError("NOT_FOUND", "Vendor not found", 404)
    return v


@app.get("/api/vendors/{vendor_id}/bank-changes", dependencies=[Depends(require_session)])
def list_bank_changes(vendor_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    _vendor_or_404(conn, vendor_id)
    return {"vendor_id": vendor_id, "secure_id_live": get_settings().secureid_live,
            "requests": verification.list_requests(conn, vendor_id)}


@app.post("/api/vendors/{vendor_id}/bank-changes")
def request_bank_change(vendor_id: str, body: BankChangeRequest, operator: str = Depends(require_session),
                        conn: sqlite3.Connection = Depends(get_conn)):
    _vendor_or_404(conn, vendor_id)
    return verification.request_change(conn, vendor_id, body.account_number, body.ifsc, body.account_holder_name,
                                       body.confirmation_note, operator)


@app.post("/api/bank-changes/{request_id}/approve")
def approve_bank_change(request_id: str, operator: str = Depends(require_session),
                        conn: sqlite3.Connection = Depends(get_conn)):
    return verification.approve_change(conn, request_id, operator)


@app.post("/api/bank-changes/{request_id}/reject")
def reject_bank_change(request_id: str, body: RejectBankChangeRequest, operator: str = Depends(require_session),
                       conn: sqlite3.Connection = Depends(get_conn)):
    return verification.reject_change(conn, request_id, operator, body.reason)


@app.get("/api/payment-plan", dependencies=[Depends(require_session)])
def payment_plan(batch_id: str, cash_budget_paise: int | None = Query(default=None, ge=0),
                 conn: sqlite3.Connection = Depends(get_conn)):
    budget = cash_budget_paise if cash_budget_paise is not None else int(db.get_setting(conn, "cash_budget_paise",
                                                                                        "100000000"))
    return priority.payment_plan(conn, batch_id, budget)


class ProposalRequest(BaseModel):
    deductions: list[ded.Deduction] | None = Field(default=None, max_length=10)  # None keeps the bill's last ones


@app.post("/api/invoices/{invoice_id}/proposal")
def create_proposal(invoice_id: str, body: ProposalRequest | None = None, lang: str = "en", operator: str = Depends(require_session),
                    conn: sqlite3.Connection = Depends(get_conn)):
    items = None if body is None or body.deductions is None else [d.model_dump() for d in body.deductions]
    p = approval.create_proposal(conn, invoice_id, operator, items)
    return _proposal_view(conn, p["proposal_id"], lang)


@app.post("/api/batches/{batch_id}/proposals")
def prepare_bulk(batch_id: str, body: BulkProposalRequest, operator: str = Depends(require_session),
                 conn: sqlite3.Connection = Depends(get_conn)):
    """Prepare proposals for this Friday's plan (within the cash budget) or for every eligible bill.

    Preparation only: each payment still needs its own authenticated approval and execute click.
    """
    if not db.row(conn, "SELECT 1 AS x FROM batches WHERE batch_id=?", (batch_id,)):
        raise NiptaError("NOT_FOUND", "Batch not found", 404)
    if body.scope == "plan":
        budget = body.cash_budget_paise if body.cash_budget_paise is not None else int(
            db.get_setting(conn, "cash_budget_paise", "100000000"))
        targets = [e["invoice_id"] for e in priority.payment_plan(conn, batch_id, budget)["selected"]]
    else:
        targets = [r["invoice_id"] for r in conn.execute(
            "SELECT invoice_id FROM invoices WHERE batch_id=? AND decision='ELIGIBLE' ORDER BY ingested_seq",
            (batch_id,))]
    created, already, skipped = [], [], []
    for invoice_id in targets:
        try:
            p = approval.create_proposal(conn, invoice_id, operator)
            created.append({"invoice_id": invoice_id, "proposal_id": p["proposal_id"],
                            "amount_paise": p["snapshot"]["amount_paise"]})
        except NiptaError as exc:
            if exc.code == "PROPOSAL_EXISTS":
                already.append({"invoice_id": invoice_id, "proposal_id": (exc.detail or {}).get("proposal_id")})
            else:
                skipped.append({"invoice_id": invoice_id, "code": exc.code, "reason": exc.message})
    db.audit(conn, operator, "BULK_PREPARE", batch_id,
             {"scope": body.scope, "created": [c["invoice_id"] for c in created],
              "already_prepared": [a["invoice_id"] for a in already], "skipped": [s["invoice_id"] for s in skipped]},
             batch_id=batch_id)
    return {"scope": body.scope, "created": created, "already_prepared": already, "skipped": skipped,
            "total_paise": sum(c["amount_paise"] for c in created)}


def _batch_or_404(conn, batch_id: str) -> None:
    if not db.row(conn, "SELECT 1 AS x FROM batches WHERE batch_id=?", (batch_id,)):
        raise NiptaError("NOT_FOUND", "Batch not found", 404)


@app.get("/api/batches/{batch_id}/approval-queue")
def approval_queue(batch_id: str, lang: str = "en", operator: str = Depends(require_session),
                   conn: sqlite3.Connection = Depends(get_conn)):
    """Prepared proposals waiting for approval, and approved ones not yet sent."""
    _batch_or_404(conn, batch_id)
    rows = db.rows(conn, "SELECT p.proposal_id FROM payment_proposals p JOIN invoices i ON i.invoice_id=p.invoice_id"
                         " WHERE i.batch_id=? AND p.state IN ('READY_FOR_APPROVAL','AUTHORIZED')"
                         " AND NOT EXISTS (SELECT 1 FROM payment_attempts a WHERE a.proposal_id=p.proposal_id)"
                         " ORDER BY p.created_at", (batch_id,))
    views = [_proposal_view(conn, r["proposal_id"], lang) for r in rows]
    now = db.now()
    items = [{
        "proposal_id": v["proposal_id"], "invoice_id": v["invoice_id"], "state": v["state"],
        "vendor": v["vendor"], "invoice_number": v["invoice_number"],
        "amount_paise": v["snapshot"]["amount_paise"], "amount_display": v["amount_display"],
        "invoice_total_display": v["invoice_total_display"], "deductions": v["deductions"],
        "beneficiary_display": v["beneficiary_display"], "verification_label": v["verification_label"],
        "dispatch_mode": v["dispatch_mode"], "snapshot_hash": v["snapshot_hash"],
        "expires_at": v["expires_at"], "expired": now > v["expires_at"],
    } for v in views]
    return {"to_approve": [i for i in items if i["state"] == "READY_FOR_APPROVAL"],
            "to_send": [i for i in items if i["state"] == "AUTHORIZED"]}


@app.post("/api/batches/{batch_id}/approve-bulk")
def approve_bulk(batch_id: str, body: BulkApproveRequest, operator: str = Depends(require_session),
                 conn: sqlite3.Connection = Depends(get_conn)):
    """Approve several proposals with one confirmation. Each is re-checked and approved on its own snapshot."""
    _batch_or_404(conn, batch_id)
    ids = [i.proposal_id for i in body.items]
    if len(set(ids)) != len(ids):
        raise NiptaError("DUPLICATE_ITEMS", "A proposal appears more than once", 400)
    total = 0
    for item in body.items:
        p = db.row(conn, "SELECT p.snapshot_json FROM payment_proposals p JOIN invoices i ON i.invoice_id=p.invoice_id"
                         " WHERE p.proposal_id=? AND i.batch_id=?", (item.proposal_id, batch_id))
        if p is None:
            raise NiptaError("NOT_FOUND", f"Proposal {item.proposal_id} is not in this batch", 404)
        total += json.loads(p["snapshot_json"])["amount_paise"]
    if total != body.confirm_total_paise:
        raise NiptaError("TOTAL_MISMATCH", f"Selected proposals total {format_inr(total)}, but "
                         f"{format_inr(body.confirm_total_paise)} was confirmed. Nothing was approved.", 409)
    results = []
    for item in body.items:
        try:
            v = approval.approve(conn, item.proposal_id, operator, item.snapshot_hash)
            results.append({"proposal_id": item.proposal_id, "invoice_id": v["invoice_id"], "outcome": "AUTHORIZED"})
        except NiptaError as exc:
            inv = db.row(conn, "SELECT invoice_id FROM payment_proposals WHERE proposal_id=?", (item.proposal_id,))
            results.append({"proposal_id": item.proposal_id, "invoice_id": inv["invoice_id"] if inv else None,
                            "outcome": exc.code, "reason": exc.message})
    db.audit(conn, operator, "BULK_APPROVE", batch_id,
             {"confirmed_total_paise": body.confirm_total_paise,
              "approved": [r["invoice_id"] for r in results if r["outcome"] == "AUTHORIZED"],
              "refused": [{"invoice_id": r["invoice_id"], "code": r["outcome"]} for r in results
                          if r["outcome"] != "AUTHORIZED"]}, batch_id=batch_id)
    return {"results": results, "approved": sum(r["outcome"] == "AUTHORIZED" for r in results)}


@app.post("/api/batches/{batch_id}/execute-bulk")
def execute_bulk(batch_id: str, body: BulkExecuteRequest, lang: str = "en", operator: str = Depends(require_session),
                 conn: sqlite3.Connection = Depends(get_conn)):
    """Send each approved proposal once (same single-payout path, own fixed transfer ID). One failure doesn't stop the rest."""
    _batch_or_404(conn, batch_id)
    results = []
    for pid in dict.fromkeys(body.proposal_ids):
        p = db.row(conn, "SELECT p.invoice_id FROM payment_proposals p JOIN invoices i ON i.invoice_id=p.invoice_id"
                         " WHERE p.proposal_id=? AND i.batch_id=?", (pid, batch_id))
        if p is None:
            results.append({"proposal_id": pid, "outcome": "NOT_FOUND"})
            continue
        try:
            a = execution.execute_approved_payout(conn, pid, operator)
            results.append({"proposal_id": pid, "invoice_id": p["invoice_id"], "outcome": a["status"],
                            "mode": a["mode"], "transfer_id": a["transfer_id"],
                            "status_text": explain.explain_attempt(a, lang)})
        except NiptaError as exc:
            results.append({"proposal_id": pid, "invoice_id": p["invoice_id"], "outcome": exc.code, "reason": exc.message})
    db.audit(conn, operator, "BULK_EXECUTE", batch_id,
             {"results": [{"invoice_id": r.get("invoice_id"), "outcome": r["outcome"]} for r in results]},
             batch_id=batch_id)
    return {"results": results}


@app.get("/api/proposals/{proposal_id}", dependencies=[Depends(require_session)])
def get_proposal(proposal_id: str, lang: str = "en", conn: sqlite3.Connection = Depends(get_conn)):
    return _proposal_view(conn, proposal_id, lang)


@app.post("/api/proposals/{proposal_id}/approve")
def approve_proposal(proposal_id: str, body: ApproveRequest, lang: str = "en",
                     operator: str = Depends(require_session), conn: sqlite3.Connection = Depends(get_conn)):
    approval.approve(conn, proposal_id, operator, body.snapshot_hash)
    return _proposal_view(conn, proposal_id, lang)


@app.post("/api/proposals/{proposal_id}/execute")
def execute_proposal(proposal_id: str, lang: str = "en", operator: str = Depends(require_session),
                     conn: sqlite3.Connection = Depends(get_conn)):
    execution.execute_approved_payout(conn, proposal_id, operator)
    return _proposal_view(conn, proposal_id, lang)


@app.get("/api/proposals/{proposal_id}/status", dependencies=[Depends(require_session)])
def proposal_status(proposal_id: str, lang: str = "en", conn: sqlite3.Connection = Depends(get_conn)):
    attempt = db.row(conn, "SELECT attempt_id FROM payment_attempts WHERE proposal_id=?", (proposal_id,))
    if attempt:
        status.reconcile(conn, attempt["attempt_id"])
    return _proposal_view(conn, proposal_id, lang)


@app.post("/api/webhooks/cashfree")
async def cashfree_webhook(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    raw = await request.body()  # raw bytes before any JSON parsing
    code, body = status.process_webhook(conn, raw, request.headers.get("x-webhook-timestamp"),
                                        request.headers.get("x-webhook-signature"))
    return JSONResponse(status_code=code, content=body)


MAX_VOICE_BYTES = 10 * 1024 * 1024
NOT_HEARD = {"en": "I didn't catch that. Please try again or type your question.",
             "kn": "ಸರಿಯಾಗಿ ಕೇಳಿಸಲಿಲ್ಲ. ದಯವಿಟ್ಟು ಮತ್ತೆ ಹೇಳಿ ಅಥವಾ ಟೈಪ್ ಮಾಡಿ.",
             "hi": "मैं समझ नहीं पाया। कृपया दोबारा बोलें या टाइप करें।"}


def _hear(audio: UploadFile, language: str) -> dict:
    """Audio -> Sarvam transcript. Silence comes back as a stray word in a low-confidence language; drop that."""
    if not get_settings().stt_live:
        raise NiptaError("STT_UNAVAILABLE", "Sarvam speech-to-text is not enabled; type the question instead", 409)
    content = audio.file.read()
    if not content or len(content) > MAX_VOICE_BYTES:
        raise NiptaError("AUDIO_REJECTED", "Audio is empty or larger than 10 MB", 400)
    try:
        stt = sarvam.transcribe(content, audio.filename or "question.webm", audio.content_type or "",
                                None if language == "auto" else language)
    except sarvam.SarvamError as exc:
        raise NiptaError("STT_ERROR", f"Speech-to-text failed: {exc}", 502)
    lang = sarvam.CODE_TO_LANG.get(stt["language_code"] or "")
    prob = stt.get("language_probability")
    if lang is None and isinstance(prob, (int, float)) and prob < 0.5:
        stt["transcript"] = ""
    stt["reply_language"] = lang or (language if language in ("en", "kn", "hi") else "en")
    return stt


def _audit_heard(conn, operator: str, batch_id: str, stt: dict) -> None:
    db.audit(conn, operator, "VOICE_TRANSCRIBED", None,
             {"language_code": stt["language_code"], "chars": len(stt["transcript"]),
              "transcript": stt["transcript"][:300], "request_id": stt["request_id"]}, batch_id=batch_id)


def _with_speech(result: dict, lang: str) -> dict:
    out = {**result, "reply_audio_b64": None}
    if get_settings().tts_live:
        try:  # the spoken reply is the server's own template text, never client-supplied text
            out["reply_audio_b64"] = base64.b64encode(
                sarvam.text_to_speech(result["reply"].replace("•", ""), lang)).decode()
        except Exception as exc:  # speech is optional; the text reply stands
            out["router_note"] = (out.get("router_note") or "") + f" (spoken reply unavailable: {type(exc).__name__})"
    return out


@app.post("/api/agent/message")
def agent_message(body: AgentMessageRequest, operator: str = Depends(require_session),
                  conn: sqlite3.Connection = Depends(get_conn)):
    out = agent.handle_message(conn, operator, body.batch_id, body.text, body.language,
                               context_invoice_id=body.invoice_id)
    return _with_speech(out, body.language) if body.speak else out


@app.post("/api/speech/transcribe")
def speech_transcribe(
    audio: UploadFile = File(...),
    batch_id: str = Form(...),
    language: str = Form(default="auto"),
    final: bool = Form(default=True),
    operator: str = Depends(require_session),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Words only, nothing is asked or prepared. final=false is the live text shown while still talking."""
    stt = _hear(audio, language)
    if final:
        _audit_heard(conn, operator, batch_id, stt)
    return {"transcript": stt["transcript"], "language_code": stt["language_code"],
            "reply_language": stt["reply_language"],
            "not_heard": NOT_HEARD[stt["reply_language"]] if not stt["transcript"].strip() else None}


@app.post("/api/agent/voice")
def agent_voice(
    audio: UploadFile = File(...),
    batch_id: str = Form(...),
    language: str = Form(default="auto"),
    invoice_id: str | None = Form(default=None),
    operator: str = Depends(require_session),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Spoken question or instruction -> Sarvam speech-to-text -> the same constrained agent as typed questions.

    Voice can only ask questions or prepare proposals (with deductions); approval stays an authenticated click
    on the card.
    """
    stt = _hear(audio, language)
    _audit_heard(conn, operator, batch_id, stt)
    lang = stt["reply_language"]
    if not stt["transcript"].strip():
        result = {"router": None, "router_note": None, "reply": NOT_HEARD[lang], "tool_calls": [],
                  "stopped_early": False, "proposals": []}
    else:
        result = agent.handle_message(conn, operator, batch_id, stt["transcript"], lang,
                                      context_invoice_id=invoice_id)
    return {"transcript": stt["transcript"], "language_code": stt["language_code"], "reply_language": lang,
            **_with_speech(result, lang)}


@app.post("/api/speech/tts")
def speech(body: TTSRequest, operator: str = Depends(require_session), conn: sqlite3.Connection = Depends(get_conn)):
    if not get_settings().tts_live:
        raise NiptaError("TTS_UNAVAILABLE", "Sarvam TTS is not enabled; text explanations only", 409)
    # Only server-rendered template text is spoken, never client-supplied text.
    if body.kind == "invoice":
        _invoice_or_404(conn, body.object_id)
        text = explain.explain_invoice(conn, body.object_id, body.language)
    else:
        approval.get_proposal(conn, body.object_id)
        text = explain.explain_proposal(conn, body.object_id, body.language)
    try:
        audio = sarvam.text_to_speech(text.replace("•", ""), body.language)
    except Exception as exc:  # noqa: BLE001
        raise NiptaError("TTS_ERROR", f"{type(exc).__name__}", 502)
    return Response(content=audio, media_type="audio/wav")


@app.get("/api/audit", dependencies=[Depends(require_session)])
def audit_log(batch_id: str | None = None, object_id: str | None = None, limit: int = Query(200, le=1000),
              conn: sqlite3.Connection = Depends(get_conn)):
    sql = "SELECT * FROM audit_events"
    clauses, params = [], []
    if batch_id:
        clauses.append("(batch_id=? OR batch_id IS NULL)")
        params.append(batch_id)
    if object_id:
        clauses.append("object_id=?")
        params.append(object_id)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY event_id DESC LIMIT ?"
    params.append(limit)
    out = db.rows(conn, sql, tuple(params))
    for e in out:
        e["detail"] = json.loads(e.pop("detail_json"))
    return out


@app.get("/api/demo/reset-preview")
def demo_reset_preview(operator: str = Depends(require_session), conn: sqlite3.Connection = Depends(get_conn)):
    """What a reset would remove, so the confirmation can say it plainly."""
    if not get_settings().demo_reset_enabled:
        raise HTTPException(404, "Not found")
    count = lambda sql: db.row(conn, sql)["n"]
    return {
        "bills": count("SELECT COUNT(*) AS n FROM invoices"),
        "uploads": count("SELECT COUNT(*) AS n FROM documents WHERE mime IN ('application/pdf','image/png','image/jpeg')"),
        "approved_vendors": count("SELECT COUNT(*) AS n FROM audit_events WHERE action='VENDOR_APPROVED'"),
        "payments": count("SELECT COUNT(*) AS n FROM payment_attempts"),
        "sandbox_in_flight": count("SELECT COUNT(*) AS n FROM payment_attempts WHERE mode='CASHFREE_SANDBOX'"
                                   " AND status IN ('REQUEST_RESERVED','INITIATED','PENDING','UNKNOWN')"),
    }


@app.post("/api/demo/reset")
def demo_reset(body: dict, operator: str = Depends(require_session), conn: sqlite3.Connection = Depends(get_conn)):
    """Wipe all data and reload the six demo bills. Needs the operator to type RESET."""
    if not get_settings().demo_reset_enabled:
        raise HTTPException(404, "Not found")
    if (body or {}).get("confirm") != "RESET":
        raise NiptaError("CONFIRMATION_REQUIRED", 'Type RESET to confirm', 400)
    from .seed import reset_demo
    batch_id = reset_demo(conn, operator)
    return {"batch_id": batch_id, "bills": db.row(conn, "SELECT COUNT(*) AS n FROM invoices")["n"]}


@app.post("/api/dev/provider-event")
def inject_provider_event(body: ProviderEventRequest, operator: str = Depends(require_session),
                          conn: sqlite3.Connection = Depends(get_conn)):
    if not get_settings().test_mode:
        raise HTTPException(404, "Not found")
    a = db.row(conn, "SELECT * FROM payment_attempts WHERE transfer_id=?", (body.transfer_id,))
    if a is None:
        raise NiptaError("NOT_FOUND", "Unknown transfer_id", 404)
    if a["mode"] != "TEST_PROVIDER":
        raise NiptaError("TEST_INJECTION_REFUSED",
                         "Test events are only accepted for TEST_PROVIDER attempts, never real sandbox payouts", 403)
    outcome = status.apply_provider_status(conn, a["attempt_id"], body.status, body.status_code, "TEST_INJECTION",
                                           {"label": "TEST_INJECTION", "operator_id": operator})
    return {"outcome": outcome, "proposal": _proposal_view(conn, a["proposal_id"])}


class FreshStaticFiles(StaticFiles):
    """Revalidate on every load, so a browser never pairs an old index.html with a new app.js."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


if STATIC_DIR.exists():
    app.mount("/", FreshStaticFiles(directory=STATIC_DIR, html=True), name="static")
