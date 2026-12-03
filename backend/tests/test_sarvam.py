"""Sarvam integration paths against a mock that follows the documented contracts (docs.sarvam.ai, 2026-11-21):
Document AI extract jobs for handwritten / regional invoices, speech-to-text questions, TTS replies, chat routing.
"""
from __future__ import annotations

import base64
import io
import json

import httpx
import pytest

from backend import agent, config, db
from backend.integrations import http as http_mod
from backend.integrations import sarvam


class SarvamMock:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.status_sequence = ["pending", "running", "completed"]
        self.result = {}
        self.annotations = {}
        self.transcript = ("ಯಾವ ಬಿಲ್‌ಗಳು ಸರಿಯಾಗಿವೆ?", "kn-IN")
        self.tool_calls = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/doc-ai/v1/job/extract" and request.method == "POST":
            return httpx.Response(201, json={"job_id": "job-1", "status": "pending", "run_id": "run-1"})
        if path == "/doc-ai/v1/job/job-1/status":
            st = self.status_sequence.pop(0) if len(self.status_sequence) > 1 else self.status_sequence[0]
            return httpx.Response(200, json={"job_id": "job-1", "status": st, "usage": {}, "created_at": "",
                                             "updated_at": ""})
        if path == "/doc-ai/v1/job/job-1/results":
            assert request.url.params["format"] == "json"
            return httpx.Response(200, json={"type": "extract", "job_id": "job-1", "status": "completed",
                                             "result": self.result, "annotations": self.annotations, "version": 1})
        if path == "/speech-to-text":
            text, code = self.transcript
            return httpx.Response(200, json={"request_id": "r1", "transcript": text, "language_code": code})
        if path == "/text-to-speech":
            return httpx.Response(200, json={"request_id": "r2", "audios": [base64.b64encode(b"RIFFwav").decode()]})
        if path == "/v1/chat/completions":
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": None,
                                                                      "tool_calls": self.tool_calls}}]})
        return httpx.Response(404, json={"error": {"message": "unexpected", "code": "not_found_error"}})

    def bodies(self, path):
        return [r for r in self.requests if r.url.path == path]


@pytest.fixture
def sarvam_mock():
    m = SarvamMock()
    http_mod.TRANSPORTS["sarvam"] = httpx.MockTransport(m.handler)
    sarvam.POLL_SECONDS = 0
    return m


def live(**kw):
    return config.override(sarvam_api_key="sk_test", **kw)


HANDWRITTEN_KANNADA = {
    "language": "kn-IN",
    "vendor_name": "ಕೊಯಮತ್ತೂರು ಪ್ಯಾಕಿಂಗ್",
    "invoice_number": "CP-215",
    "invoice_date": "೧೮/೧೧/೨೦೨೬",
    "due_date": "03/12/2026",
    "line_items": [{"description": "ರಟ್ಟಿನ ಪೆಟ್ಟಿಗೆಗಳು (boxes)", "quantity": "೨೫", "unit_price": "₹80",
                    "line_total": 2000}],  # Doc AI may return a number; it must be stringified
    "subtotal": "₹2,000",
    "tax_lines": [],
    "tax_inclusive": False,
    "stated_total": "₹೨,೦೦೦",
    "amount_in_words": "Rupees Two Thousand Only",
    "bank_account": "XXXX6011",
    "ifsc": None,
    "notes": "ಕೈಬರಹದ ಬಿಲ್",
}


def _upload_and_process(client, name="bill.jpg", mime="image/jpeg"):
    r = client.post("/api/batches", files={"files": (name, io.BytesIO(b"\xff\xd8\xff fake jpeg " + name.encode()), mime)})
    assert r.status_code == 200, r.text
    bid = r.json()["batch_id"]
    client.post(f"/api/batches/{bid}/process")
    return client.get(f"/api/batches/{bid}").json()


def test_doc_ai_handwritten_kannada_invoice(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True)
    sarvam_mock.result = HANDWRITTEN_KANNADA
    sarvam_mock.annotations = {"stated_total": {"confidence": 0.93, "sources": []},
                               "line_items": [{"line_total": {"confidence": 0.9}, "quantity": {"confidence": 0.88}}]}
    batch = _upload_and_process(client)
    inv = batch["invoices"][0]
    assert inv["extraction_source"] == "LIVE_SARVAM_VISION"
    assert inv["vendor_id"] == "V-COIMBATORE-PACKING"          # Kannada-script vendor resolved
    assert inv["stated_total_paise"] == 200000                  # Kannada digits parsed
    assert inv["decision"] == "ELIGIBLE", inv["findings"]
    submit = sarvam_mock.bodies("/doc-ai/v1/job/extract")[0]
    assert submit.headers["api-subscription-key"] == "sk_test"
    body = submit.content.decode(errors="replace")
    assert 'name="schema"' in body and '"type": "object"' in body and 'name="file"' in body
    assert len(sarvam_mock.bodies("/doc-ai/v1/job/job-1/status")) >= 2  # polled until terminal


def test_doc_ai_low_confidence_goes_to_review(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True)
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-216"}
    sarvam_mock.annotations = {"stated_total": {"confidence": 0.41}}
    inv = _upload_and_process(client, "smudged.jpg")["invoices"][0]
    assert inv["decision"] == "REVIEW"
    assert any(f["code"] == "LOW_CONFIDENCE_FIELD" for f in inv["findings"])


def test_doc_ai_partial_job_forces_review(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True)
    sarvam_mock.status_sequence = ["partially_completed"]
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-217"}
    inv = _upload_and_process(client, "partial.jpg")["invoices"][0]
    assert any(f["code"] == "LOW_CONFIDENCE_FIELD" for f in inv["findings"])


def test_doc_ai_failed_job_is_unreadable(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True)
    sarvam_mock.status_sequence = ["failed"]
    inv = _upload_and_process(client, "blank.jpg")["invoices"][0]
    assert [f["code"] for f in inv["findings"]] == ["DOCUMENT_UNREADABLE"]
    assert inv["decision"] == "REVIEW"


def test_doc_ai_timeout_is_unreadable(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True, sarvam_doc_ai_timeout_seconds=0)
    sarvam_mock.status_sequence = ["running"]
    inv = _upload_and_process(client, "slow.jpg")["invoices"][0]
    assert inv["decision"] == "REVIEW" and inv["findings"][0]["code"] == "DOCUMENT_UNREADABLE"


def test_chat_extraction_mode_uses_v1_with_image(client, conn, sarvam_mock, monkeypatch):
    live(sarvam_vision_enabled=True, sarvam_extraction_mode="chat")
    content = json.dumps(HANDWRITTEN_KANNADA | {"invoice_number": "CP-218", "field_confidence": {"stated_total": 0.95}})

    def handler(request):
        sarvam_mock.requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    http_mod.TRANSPORTS["sarvam"] = httpx.MockTransport(handler)
    inv = _upload_and_process(client, "chat.png", "image/png")["invoices"][0]
    req = sarvam_mock.requests[-1]
    assert req.url.path == "/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk_test" and req.headers["api-subscription-key"] == "sk_test"
    payload = json.loads(req.content)
    assert payload["model"] == "sarvam-105b"
    assert payload["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert inv["decision"] == "ELIGIBLE", inv["findings"]


def test_voice_question_kannada(client, conn, sarvam_mock):
    live(sarvam_stt_enabled=True, sarvam_tts_enabled=True)
    r = client.post("/api/agent/voice", data={"batch_id": conn.batch_id, "language": "auto"},
                    files={"audio": ("question.webm", io.BytesIO(b"webm-bytes"), "audio/webm")})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["transcript"] == "ಯಾವ ಬಿಲ್‌ಗಳು ಸರಿಯಾಗಿವೆ?" and out["reply_language"] == "kn"
    assert [c["tool"] for c in out["tool_calls"]] == ["list_bills"]
    assert "ಪಾವತಿಗೆ ಸಿದ್ಧ" in out["reply"] and "INV-E" in out["reply"]  # grounded Kannada overview
    assert base64.b64decode(out["reply_audio_b64"]) == b"RIFFwav"
    stt = sarvam_mock.bodies("/speech-to-text")[0].content.decode(errors="replace")
    assert "saaras:v4" in stt and "unknown" in stt and 'name="file"' in stt
    tts = json.loads(sarvam_mock.bodies("/text-to-speech")[0].content)
    assert tts["language_code"] == "kn-IN" and tts["model"] == "bulbul:v3" and len(tts["text"]) <= 2500
    assert db.rows(conn, "SELECT * FROM payment_proposals") == []


def test_voice_pay_request_only_prepares_proposal(client, conn, sarvam_mock):
    live(sarvam_stt_enabled=True)
    sarvam_mock.transcript = ("कोयंबटूर पैकिंग का भुगतान करो", "hi-IN")
    out = client.post("/api/agent/voice", data={"batch_id": conn.batch_id},
                      files={"audio": ("q.webm", io.BytesIO(b"x"), "audio/webm")}).json()
    assert [c["tool"] for c in out["tool_calls"]] == ["prepare_payment_proposal"]
    assert out["proposals"][0]["invoice_id"] == "INV-E"
    assert db.rows(conn, "SELECT * FROM payment_attempts") == []  # nothing sent; approval still needs a click


def test_voice_disabled(client, sarvam_mock):
    r = client.post("/api/agent/voice", data={"batch_id": "x"}, files={"audio": ("q.webm", io.BytesIO(b"x"))})
    assert r.status_code == 409 and r.json()["error"] == "STT_UNAVAILABLE"


@pytest.mark.parametrize("text,lang,expect", [
    ("Which invoices are valid?", "en", "ready to pay"),
    ("कौन से इनवॉइस सही हैं?", "hi", "भुगतान के लिए तैयार"),
    ("ಯಾವ ಇನ್‌ವಾಯ್ಸ್‌ಗಳು ಸರಿಯಾಗಿವೆ?", "kn", "ಪಾವತಿಗೆ ಸಿದ್ಧ"),
])
def test_which_invoices_are_valid(conn, text, lang, expect):
    out = agent.handle_message(conn, "OP", conn.batch_id, text, lang)
    assert [c["tool"] for c in out["tool_calls"]] == ["list_bills"]
    assert expect in out["reply"]
    assert "INV-E" in out["reply"] and "INV-D" not in out["reply"] and "INV-B" not in out["reply"]  # only what was asked


def test_chat_router_endpoint(conn, sarvam_mock):
    live(sarvam_chat_enabled=True)
    sarvam_mock.tool_calls = [{"id": "call-1", "type": "function",
                               "function": {"name": "explain_findings", "arguments": '{"invoice_id": "INV-C"}'}}]
    out = agent.handle_message(conn, "OP", conn.batch_id, "why is the kaveri bill held?")
    assert out["router"] == "SARVAM_CHAT" and out["tool_calls"][0]["invoice_id"] == "INV-C"
    req = sarvam_mock.bodies("/v1/chat/completions")[0]
    assert req.headers["authorization"] == "Bearer sk_test"
    assert json.loads(req.content)["tools"][0]["type"] == "function"


def test_batch_summary(client, conn):
    s = client.get(f"/api/batches/{conn.batch_id}").json()["summary"]
    assert s["by_decision"] == {"ELIGIBLE": 2, "REVIEW": 2, "BLOCKED": 2} and s["total"] == 6
    assert s["by_finding_code"]["CHANGED_BENEFICIARY"] == 1


def test_absent_field_zero_confidence_is_not_a_review(client, conn, sarvam_mock):
    """Observed live: Document AI scores absent fields 0.0. A bill with no bank details must stay eligible (T09)."""
    live(sarvam_vision_enabled=True)
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-219", "bank_account": None, "ifsc": None}
    sarvam_mock.annotations = {"stated_total": {"confidence": 1.0}, "bank_account": {"confidence": 0.0},
                               "ifsc": {"confidence": 0.0}, "notes": {"confidence": 0.0}}
    inv = _upload_and_process(client, "nobank.jpg")["invoices"][0]
    assert inv["decision"] == "ELIGIBLE", inv["findings"]


@pytest.mark.parametrize("field", ["bank_account", "ifsc", "invoice_number"])
def test_doc_ai_numeric_identifier_is_refused(field):
    # 001234567890 as a number would come back as 1234567890 and look like a changed account.
    with pytest.raises(sarvam.ExtractionFailed, match="as a number"):
        sarvam.doc_ai_result_to_raw({"vendor_name": "Kaveri", field: 1234567890}, {}, partial=False)


def test_doc_ai_language_sent_only_when_configured(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True, sarvam_doc_ai_language="kn-IN")
    sarvam_mock.result = HANDWRITTEN_KANNADA
    _upload_and_process(client, "lang.jpg")
    assert b'name="language"' in sarvam_mock.bodies("/doc-ai/v1/job/extract")[0].content


@pytest.mark.parametrize("spoken", ["ಈಸ್ಟರ್ನ್ ಹಾರ್ಡ್\u200cವೇರ್ ಬಿಲ್ ಯಾಕೆ ತಡೆಹಿಡಿಯಲಾಗಿದೆ?",
                                    "ಈಸ್ಟರ್ನ್ ಹಾರ್ಡ್ವೇರ್ ಬಿಲ್ ಯಾಕೆ ತಡೆಹಿಡಿಯಲಾಗಿದೆ?"])
def test_kannada_vendor_name_with_or_without_zwnj(conn, spoken):
    out = agent.handle_message(conn, "OP", conn.batch_id, spoken, "kn")
    assert [(c["tool"], c["invoice_id"]) for c in out["tool_calls"]] == [("explain_findings", "INV-D")]
    assert "ಉಳಿಸಿದ ಖಾತೆ" in out["reply"]  # changed-beneficiary explanation in Kannada


def test_kannada_paid_question_is_status_not_payment(conn):
    out = agent.handle_message(conn, "OP", conn.batch_id, "INV-E ಪಾವತಿಸಿದ ಸ್ಥಿತಿ ಏನು?", "kn")
    assert [c["tool"] for c in out["tool_calls"]] == ["get_payment_status"]


def test_unreadable_upload_is_re_extracted_after_enabling_vision(client, conn, sarvam_mock):
    """Uploaded while vision was off -> DOCUMENT_UNREADABLE; enabling vision + Re-run checks recovers it."""
    inv = _upload_and_process(client, "uploaded_while_off.png", "image/png")["invoices"][0]
    assert [f["code"] for f in inv["findings"]] == ["DOCUMENT_UNREADABLE"]
    live(sarvam_vision_enabled=True)
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-220"}
    out = client.post(f"/api/invoices/{inv['invoice_id']}/checks").json()
    assert out["extraction_source"] == "LIVE_SARVAM_VISION"
    assert out["stated_total_paise"] == 200000 and out["decision"] == "ELIGIBLE", out["findings"]
    assert len(sarvam_mock.bodies("/doc-ai/v1/job/extract")) == 1
    client.post(f"/api/invoices/{inv['invoice_id']}/checks")  # already extracted: no second OCR job
    assert len(sarvam_mock.bodies("/doc-ai/v1/job/extract")) == 1


def test_duplicate_upload_points_to_existing_invoice(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True)
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-221"}
    first = _upload_and_process(client, "same.jpg")
    batches_before = len(client.get("/api/batches").json())
    r = client.post("/api/batches", files={"files": ("same-again.jpg", io.BytesIO(b"\xff\xd8\xff fake jpeg same.jpg"),
                                                     "image/jpeg")}).json()
    assert r["all_duplicates"] is True and r["batch_id"] == first["batch_id"]
    assert r["documents"][0]["existing_invoice_id"] == first["invoices"][0]["invoice_id"]
    assert len(client.get("/api/batches").json()) == batches_before  # no new (empty) batch
    assert db.row(conn, "SELECT COUNT(*) AS n FROM invoices WHERE invoice_number_raw='CP-221'")["n"] == 1


def test_process_response_reports_new_documents_and_summary(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True)
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-222"}
    bid = client.post("/api/batches", files={"files": ("p.jpg", io.BytesIO(b"\xff\xd8\xff p"), "image/jpeg")}).json()["batch_id"]
    r = client.post(f"/api/batches/{bid}/process").json()
    assert r["new_documents"] == 1 and r["summary"]["total"] == 1
    again = client.post(f"/api/batches/{bid}/process").json()
    assert again["new_documents"] == 0 and len(sarvam_mock.bodies("/doc-ai/v1/job/extract")) == 1


def test_add_bills_to_current_batch_keeps_earlier_bills(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True)
    bid = conn.batch_id  # the list being worked on (demo batch, 6 bills)
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-230"}
    r1 = client.post(f"/api/batches/{bid}/documents", files={"files": ("one.jpg", io.BytesIO(b"\xff\xd8\xff one"), "image/jpeg")}).json()
    assert r1["batch_id"] == bid
    client.post(f"/api/batches/{bid}/process")
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-231"}
    client.post(f"/api/batches/{bid}/documents", files={"files": ("two.jpg", io.BytesIO(b"\xff\xd8\xff two"), "image/jpeg")})
    client.post(f"/api/batches/{bid}/process")
    numbers = [i["invoice_number"] for i in client.get(f"/api/batches/{bid}").json()["invoices"]]
    assert len(numbers) == 8 and "CP-230" in numbers and "CP-231" in numbers  # earlier upload still listed
    assert len(client.get("/api/batches").json()) == 1  # no extra batches created


def test_process_reports_new_invoice_ids_and_upload_flag(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True)
    bid = conn.batch_id
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-240"}
    client.post(f"/api/batches/{bid}/documents", files={"files": ("new.jpg", io.BytesIO(b"\xff\xd8\xff new"), "image/jpeg")})
    r = client.post(f"/api/batches/{bid}/process").json()
    assert len(r["new_invoice_ids"]) == 1
    batch = client.get(f"/api/batches/{bid}").json()
    new = next(i for i in batch["invoices"] if i["invoice_id"] == r["new_invoice_ids"][0])
    assert new["is_upload"] is True and new["ingested_at"] > 0
    assert all(not i["is_upload"] for i in batch["invoices"] if i["invoice_id"].startswith("INV-"))  # demo fixtures
    assert client.post(f"/api/batches/{bid}/process").json()["new_invoice_ids"] == []


@pytest.mark.parametrize("text,lang,expect", [
    ("how many are safe for today", "en", "2 ready to pay"),
    ("ಇಂದು ಎಷ್ಟು ಬಿಲ್‌ಗಳು ಸುರಕ್ಷಿತ?", "kn", "2 ಪಾವತಿಗೆ ಸಿದ್ಧ"),
    ("आज कितने बिल सुरक्षित हैं?", "hi", "2 भुगतान के लिए तैयार"),
])
def test_how_many_safe_today_keyword_router(conn, text, lang, expect):
    out = agent.handle_message(conn, "OP", conn.batch_id, text, lang)
    assert [c["tool"] for c in out["tool_calls"]] == ["list_bills"]
    assert expect in out["reply"]


def test_why_question_about_a_bill_still_explains_it(conn):
    out = agent.handle_message(conn, "OP", conn.batch_id, "why is INV-C not safe today?", "en")
    assert [(c["tool"], c["invoice_id"]) for c in out["tool_calls"]] == [("explain_findings", "INV-C")]


def test_multiple_file_upload_reads_and_checks_each(client, conn, sarvam_mock):
    """Three bills in one upload: each gets its own Document AI job, invoice and checks."""
    live(sarvam_vision_enabled=True)
    results = iter([HANDWRITTEN_KANNADA | {"invoice_number": "CP-301"},
                    HANDWRITTEN_KANNADA | {"invoice_number": "CP-302", "stated_total": "₹9,999"},   # wrong total
                    HANDWRITTEN_KANNADA | {"invoice_number": "CP-303", "bank_account": "XXXX9999"}])  # changed account
    orig = sarvam_mock.handler

    def handler(request):
        if request.url.path == "/doc-ai/v1/job/extract":
            sarvam_mock.result = next(results)
            sarvam_mock.status_sequence = ["completed"]
        return orig(request)

    http_mod.TRANSPORTS["sarvam"] = httpx.MockTransport(handler)
    files = [("files", (f"bill{i}.jpg", io.BytesIO(b"\xff\xd8\xff bill %d" % i), "image/jpeg")) for i in range(3)]
    up = client.post(f"/api/batches/{conn.batch_id}/documents", files=files).json()
    assert len(up["documents"]) == 3 and not any(d["duplicate_upload"] for d in up["documents"])
    r = client.post(f"/api/batches/{conn.batch_id}/process").json()
    assert r["new_documents"] == 3 and len(r["new_invoice_ids"]) == 3
    assert len(sarvam_mock.bodies("/doc-ai/v1/job/extract")) == 3
    inv = {i["invoice_number"]: i for i in client.get(f"/api/batches/{conn.batch_id}").json()["invoices"]}
    assert inv["CP-301"]["decision"] == "ELIGIBLE"
    assert inv["CP-302"]["decision"] == "BLOCKED"   # arithmetic / words mismatch
    assert inv["CP-303"]["decision"] == "BLOCKED"   # changed beneficiary
    assert all(inv[n]["is_upload"] for n in ("CP-301", "CP-302", "CP-303"))


def test_multiple_upload_with_one_duplicate_and_one_bad_type(client, conn, sarvam_mock):
    live(sarvam_vision_enabled=True)
    sarvam_mock.result = HANDWRITTEN_KANNADA | {"invoice_number": "CP-310"}
    client.post(f"/api/batches/{conn.batch_id}/documents", files={"files": ("a.jpg", io.BytesIO(b"\xff\xd8\xff A"), "image/jpeg")})
    up = client.post(f"/api/batches/{conn.batch_id}/documents", files=[
        ("files", ("a-again.jpg", io.BytesIO(b"\xff\xd8\xff A"), "image/jpeg")),
        ("files", ("b.jpg", io.BytesIO(b"\xff\xd8\xff B"), "image/jpeg"))]).json()
    assert [d["duplicate_upload"] for d in up["documents"]] == [True, False]  # duplicate skipped, new one kept
    bad = client.post(f"/api/batches/{conn.batch_id}/documents", files=[
        ("files", ("ok.jpg", io.BytesIO(b"\xff\xd8\xff C"), "image/jpeg")),
        ("files", ("notes.txt", io.BytesIO(b"hello"), "text/plain"))])
    assert bad.status_code == 200  # the good file goes through, the bad one is reported
    assert [d["name"] for d in bad.json()["documents"]] == ["ok.jpg"]
    assert bad.json()["rejected"][0]["name"] == "notes.txt"
    only_bad = client.post(f"/api/batches/{conn.batch_id}/documents",
                           files=[("files", ("photo.heic", io.BytesIO(b"heic"), "image/heic"))])
    assert only_bad.status_code == 400 and only_bad.json()["error"] == "UPLOAD_REJECTED"


@pytest.mark.parametrize("text,lang,shown,hidden", [
    ("Which are ready?", "en", {"INV-A", "INV-E"}, {"INV-B", "INV-C", "INV-D", "INV-F"}),
    ("कौन से बिल तैयार हैं?", "hi", {"INV-A", "INV-E"}, {"INV-B", "INV-C", "INV-D", "INV-F"}),
    ("ಯಾವ ಬಿಲ್‌ಗಳು ಸಿದ್ಧವಾಗಿವೆ?", "kn", {"INV-A", "INV-E"}, {"INV-B", "INV-C", "INV-D", "INV-F"}),
    ("Which are blocked?", "en", {"INV-B", "INV-D"}, {"INV-A", "INV-C", "INV-E", "INV-F"}),
    ("Which need review?", "en", {"INV-C", "INV-F"}, {"INV-B", "INV-D", "INV-E"}),
    ("Which are not ready?", "en", {"INV-A", "INV-B", "INV-C"}, set()),
    ("Which are ready and which are blocked?", "en", {"INV-A", "INV-B"}, set()),
])
def test_list_question_shows_only_the_group_asked_for(conn, text, lang, shown, hidden):
    out = agent.handle_message(conn, "OP", conn.batch_id, text, lang)  # keyword fallback
    # INV-C's explanation legitimately names the bill it may duplicate, so look at each line's own bill.
    listed = {l.split("·")[0].split(":")[-1].strip("• ") for l in out["reply"].splitlines() if "·" in l}
    assert shown <= listed and not hidden & listed, out["reply"]
    if hidden:
        assert "Decision aid" not in out["reply"]


def test_sarvam_chooses_the_group(conn, sarvam_mock):
    live(sarvam_chat_enabled=True)
    sarvam_mock.tool_calls = [{"function": {"name": "list_bills", "arguments": '{"group": "READY"}'}}]
    out = agent.handle_message(conn, "OP", conn.batch_id, "Anything good to go?", "en")
    assert out["router"] == "SARVAM_CHAT" and len(sarvam_mock.bodies("/v1/chat/completions")) == 1
    assert "2 ready to pay" in out["reply"] and "INV-D" not in out["reply"]
    # Even wording the keyword patterns recognise goes to Sarvam.
    out = agent.handle_message(conn, "OP", conn.batch_id, "Which are ready?", "en")
    assert out["router"] == "SARVAM_CHAT" and len(sarvam_mock.bodies("/v1/chat/completions")) == 2


def test_invented_group_is_rejected(conn):
    out = agent.handle_message(conn, "OP", conn.batch_id, "x", planned_calls=[
        {"name": "list_bills", "arguments": {"group": "EVERYTHING"}}])
    assert out["tool_calls"][0]["reason_codes"] == ["INVALID_ARGUMENTS"]


def test_browser_codec_suffix_is_not_sent_to_sarvam(client, conn, sarvam_mock):
    """Chrome records audio/webm;codecs=opus, which Sarvam rejects with HTTP 400."""
    live(sarvam_stt_enabled=True)
    r = client.post("/api/speech/transcribe", data={"batch_id": conn.batch_id, "final": "false"},
                    files={"audio": ("q.webm", io.BytesIO(b"x"), "audio/webm;codecs=opus")})
    assert r.json()["transcript"] == "ಯಾವ ಬಿಲ್‌ಗಳು ಸರಿಯಾಗಿವೆ?" and r.json()["reply_language"] == "kn"
    sent = sarvam_mock.bodies("/speech-to-text")[0].content.decode(errors="replace")
    assert "Content-Type: audio/webm\r\n" in sent and "codecs" not in sent
    assert db.rows(conn, "SELECT * FROM audit_events WHERE action='VOICE_TRANSCRIBED'") == []  # preview only


def test_silence_guess_is_dropped(client, conn, monkeypatch):
    live(sarvam_stt_enabled=True)
    monkeypatch.setattr(sarvam, "transcribe", lambda *a: {
        "transcript": "ஆமாம்.", "language_code": "ta-IN", "language_probability": 0.14, "request_id": "r"})
    r = client.post("/api/speech/transcribe", data={"batch_id": conn.batch_id},
                    files={"audio": ("q.webm", io.BytesIO(b"x"), "audio/webm")}).json()
    assert r["transcript"] == "" and r["not_heard"]


def test_transcribe_needs_session(client, conn):
    client.headers.pop("Authorization")
    assert client.post("/api/speech/transcribe", data={"batch_id": "b"},
                       files={"audio": ("q.webm", io.BytesIO(b"x"))}).status_code == 401
