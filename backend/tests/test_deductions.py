"""Spoken deductions in English, Hindi and Kannada: parsing, grounding, snapshot binding and payout amount."""
from __future__ import annotations

import io

import pytest

from backend import agent, config, db, deductions as ded
from backend.errors import NiptaError
from backend.payments import approval, execution

from .conftest import add_live_verification, payouts_live
from .test_sarvam import sarvam_mock  # noqa: F401

Q, A = {"kind": "QUALITY", "amount_paise": 50000}, {"kind": "ADVANCE", "amount_paise": 100000}
INVOICES = [{"invoice_id": "INV-E", "invoice_number_raw": "CP-201"}, {"invoice_id": "U-1", "invoice_number_raw": "500"}]


@pytest.mark.parametrize("text", [
    "Pay CP-201, deduct 500 for bad quality, 1000 for advance paid and settle it",
    "deduct five hundred for bad quality and one thousand for advance",
    "deduct ₹500 for quality and Rs 1,000 advance from CP 201",
    "खराब क्वालिटी के 500 और एडवांस के 1000 काट दो",
    "खराब क्वालिटी के पाँच सौ रुपये काटो, एडवांस का एक हज़ार भी घटा दो",
    "ಕಳಪೆ ಗುಣಮಟ್ಟಕ್ಕೆ ೫೦೦, ಮುಂಗಡ ೧೦೦೦ ಕಡಿತ ಮಾಡಿ ಪಾವತಿಸಿ",
    "ಗುಣಮಟ್ಟಕ್ಕೆ ಐನೂರು ರೂಪಾಯಿ ಮತ್ತು ಮುಂಗಡ ಸಾವಿರ ರೂಪಾಯಿ ಕಡಿತ ಮಾಡಿ",
    "ಕಳಪೆ ಗುಣಮಟ್ಟಕ್ಕೆ ಐನೂರನ್ನು, ಅಡ್ವಾನ್ಸ್ ಸಾವಿರವನ್ನು ಕಳೆದು ಕೊಡಿ",
])
def test_parse_three_languages(text):
    assert ded.wants_deduction(text)
    assert [d.model_dump() for d in ded.parse(text, INVOICES)] == [Q, A]


@pytest.mark.parametrize("text,rupees", [
    ("डेढ़ हज़ार काटो", [1500]), ("साढ़े तीन हज़ार काटो", [3500]), ("एडवांस पाँच सौ दो", [500]),
    ("ಒಂದೂವರೆ ಸಾವಿರ ಕಡಿತ", [1500]), ("ಸಾವಿರದ ಐನೂರು ಕಡಿತ", [1500]), ("ಐನೂರ ಐವತ್ತು ರೂಪಾಯಿ ಕಡಿತ", [550]),
    ("one thousand five hundred", [1500]), ("2 thousand 500", [2500]), ("1.5k", [1500]), ("1000 500", [1000, 500]),
    ("₹750.50 less", [750.5]), ("deduct 500 for 2 broken boxes", [500]), ("CP-201 invoice 500", []), ("kf", []),
])
def test_amounts(text, rupees):
    assert [a / 100 for _, a in ded.spoken_amounts(text, INVOICES)] == rupees


@pytest.mark.parametrize("text", ["deduct 10 percent", "don't deduct 500", "500 मत काटो", "सवा सौ काटो", "deduct the advance",
                                  "ಶೇಕಡಾ 500 ಕಡಿತ", "500 ಕಡಿತ ಮಾಡಬೇಡಿ"])
def test_inexact_or_negated_is_refused(text):
    with pytest.raises(ded.DeductionUnclear):
        ded.parse(text, INVOICES)


def test_keyword_route_uses_open_bill_and_names_breakdown(conn):
    out = agent.handle_message(conn, "OP", conn.batch_id, "deduct 500 for bad quality, 1000 for advance and settle it",
                               "en", context_invoice_id="INV-E")
    snap = approval.get_proposal(conn, out["proposals"][0]["proposal_id"])["snapshot"]
    assert snap["deductions"] == [Q, A] and snap["invoice_total_paise"] == 320000 and snap["amount_paise"] == 170000
    assert "₹1,700" in out["reply"] and "bad quality" in out["reply"]
    assert db.rows(conn, "SELECT * FROM payment_attempts") == []


def test_no_bill_named_or_open_asks(conn):
    out = agent.handle_message(conn, "OP", conn.batch_id, "deduct 500 and pay")
    assert not out["proposals"] and "Which bill" in out["reply"]


def _plan(*deductions, iid="INV-E"):
    return [{"name": "prepare_adjusted_payment", "arguments": {
        "invoice_id": iid, "deductions": [{"amount_rupees": a, "reason": r} for a, r in deductions]}}]


@pytest.mark.parametrize("plan", [
    _plan(("900", "QUALITY")),                        # amount the operator never said
    _plan(("500", "QUALITY"), ("500", "ADVANCE")),    # said once, used twice
    _plan(("500", "QUALITY"), iid="INV-A"),           # not the bill named
    _plan(("500", "QUALITY")) * 2,
])
def test_model_plan_must_match_what_was_said(conn, plan):
    out = agent.handle_message(conn, "OP", conn.batch_id, "CP-201: deduct 500 for quality", planned_calls=plan)
    assert out["proposals"] == [] and db.rows(conn, "SELECT * FROM payment_proposals") == []


def test_model_dropping_the_deduction_never_prepares_full_amount(conn):
    full = [{"name": "prepare_payment_proposal", "arguments": {"invoice_id": "INV-E"}}]
    out = agent.handle_message(conn, "OP", conn.batch_id, "CP-201: deduct 500 for quality and pay", planned_calls=full)
    assert approval.get_proposal(conn, out["proposals"][0]["proposal_id"])["snapshot"]["amount_paise"] == 270000
    out = agent.handle_message(conn, "OP", conn.batch_id, "CP-201: deduct the advance and pay", planned_calls=full)
    assert out["proposals"] == []


def test_unused_amount_is_reported(conn):
    out = agent.handle_message(conn, "OP", conn.batch_id, "CP-201: deduct 500 for quality, 1000 for advance",
                               planned_calls=_plan(("500", "QUALITY")))
    assert "also heard ₹1,000" in out["reply"]


def test_replacing_cancels_old_approval_and_new_one_needs_approving(conn):
    p1 = approval.create_proposal(conn, "INV-E", "OP")
    approval.approve(conn, p1["proposal_id"], "OP", p1["snapshot_hash"])
    p2 = approval.create_proposal(conn, "INV-E", "OP", [Q])
    assert p2["state"] == "READY_FOR_APPROVAL"
    for p in (p1, p2):
        with pytest.raises(NiptaError) as e:
            execution.execute_approved_payout(conn, p["proposal_id"], "OP")
        assert e.value.code == "NOT_AUTHORIZED"


def test_net_amount_is_paid_and_deductions_survive_a_failure(conn, cashfree):
    payouts_live()
    add_live_verification(conn, "BEN-CP")
    p = approval.create_proposal(conn, "INV-E", "OP", [Q, A])
    approval.approve(conn, p["proposal_id"], "OP", p["snapshot_hash"])
    cashfree.post_mode = "400"
    assert execution.execute_approved_payout(conn, p["proposal_id"], "OP")["status"] == "FAILED"
    assert float(cashfree.posts[0]["transfer_amount"]) == 1700
    again = approval.create_proposal(conn, "INV-E", "OP")  # plain "Prepare payment"
    assert again["snapshot"]["amount_paise"] == 170000


def test_sent_payment_cannot_be_adjusted(conn, cashfree):
    payouts_live()
    add_live_verification(conn, "BEN-CP")
    p = approval.create_proposal(conn, "INV-E", "OP")
    approval.approve(conn, p["proposal_id"], "OP", p["snapshot_hash"])
    execution.execute_approved_payout(conn, p["proposal_id"], "OP")
    with pytest.raises(NiptaError) as e:
        approval.create_proposal(conn, "INV-E", "OP", [Q])
    assert e.value.code == "PAYMENT_EXISTS"


def test_deductions_must_leave_something_and_bad_input_keeps_old_proposal(conn):
    p = approval.create_proposal(conn, "INV-E", "OP", [Q])
    with pytest.raises(NiptaError) as e:
        approval.create_proposal(conn, "INV-E", "OP", [{"kind": "ADVANCE", "amount_paise": 320000}])
    assert e.value.code == "DEDUCTIONS_TOO_LARGE"
    assert approval.get_proposal(conn, p["proposal_id"])["state"] == "READY_FOR_APPROVAL"


def test_tampered_stored_deductions_are_stale(conn):
    p = approval.create_proposal(conn, "INV-E", "OP", [Q])
    conn.execute("UPDATE payment_proposals SET snapshot_json=replace(snapshot_json, '50000', '10000')")
    with pytest.raises(NiptaError) as e:
        approval.approve(conn, p["proposal_id"], "OP", p["snapshot_hash"])
    assert e.value.code == "APPROVAL_STALE"


def test_api_remove_deduction_and_validation(client):
    url = "/api/invoices/INV-E/proposal"
    r = client.post(url, json={"deductions": [Q, A]}).json()
    assert [d["label"] for d in r["deductions"]] == ["bad quality", "advance already paid"]
    assert client.post(url, json={"deductions": []}).json()["snapshot"]["amount_paise"] == 320000
    assert client.post(url, json={"deductions": [{"kind": "ADVANCE", "amount_paise": -5}]}).status_code == 422
    assert client.post(url).json()["error"] == "PROPOSAL_EXISTS"


def test_voice_kannada_end_to_end(client, conn, sarvam_mock):  # noqa: F811
    config.override(sarvam_api_key="sk_test", sarvam_stt_enabled=True)
    sarvam_mock.transcript = ("ಕಳಪೆ ಗುಣಮಟ್ಟಕ್ಕೆ 500, ಮುಂಗಡ 1000 ಕಡಿತ ಮಾಡಿ ಪಾವತಿಸಿ", "kn-IN")
    out = client.post("/api/agent/voice", data={"batch_id": conn.batch_id, "invoice_id": "INV-E"},
                      files={"audio": ("q.webm", io.BytesIO(b"x"), "audio/webm")}).json()
    assert out["reply_language"] == "kn" and "₹1,700" in out["reply"] and "ಮುಂಗಡ" in out["reply"]
    assert out["proposals"][0]["invoice_id"] == "INV-E"


def test_spoken_approve_opens_the_waiting_card_and_approves_nothing(conn):
    p = approval.create_proposal(conn, "INV-E", "OP", [Q])
    for text in ("approve this", "INV-E approved."):
        out = agent.handle_message(conn, "OP", conn.batch_id, text, "en", context_invoice_id="INV-E")
        assert out["proposals"][0]["proposal_id"] == p["proposal_id"]
        assert "PROPOSAL_EXISTS" not in out["reply"] and "₹2,700" in out["reply"] and "Only you can approve" in out["reply"]
        assert approval.get_proposal(conn, p["proposal_id"])["state"] == "READY_FOR_APPROVAL"


def test_pay_again_after_sending_never_says_nothing_was_sent(conn, cashfree):
    payouts_live()
    add_live_verification(conn, "BEN-CP")
    p = approval.create_proposal(conn, "INV-E", "OP")
    approval.approve(conn, p["proposal_id"], "OP", p["snapshot_hash"])
    execution.execute_approved_payout(conn, p["proposal_id"], "OP")
    out = agent.handle_message(conn, "OP", conn.batch_id, "approve INV-E", "en")
    assert "Nothing has been sent" not in out["reply"] and "PAYMENT_EXISTS" not in out["reply"] and "NPT_" in out["reply"]


def test_paying_a_blocked_bill_explains_why(conn):
    out = agent.handle_message(conn, "OP", conn.batch_id, "approve INV-D", "en")
    assert out["proposals"] == [] and "saved account" in out["reply"] and "NOT_ELIGIBLE" not in out["reply"]


@pytest.mark.parametrize("text", ["don't approve this", "do not pay INV-E", "इसे अप्रूव मत करो", "ಇದನ್ನು ಪಾವತಿಸಬೇಡಿ",
                                  "ಅನುಮೋದಿಸಬೇಡಿ"])
def test_dont_pay_prepares_nothing(conn, text):
    out = agent.handle_message(conn, "OP", conn.batch_id, text, "en", context_invoice_id="INV-E")
    assert out["proposals"] == [] and db.rows(conn, "SELECT * FROM payment_proposals") == []
