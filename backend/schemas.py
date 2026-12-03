"""Pydantic models for extraction output and API payloads. All money is integer paise."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Severity = Literal["BLOCK", "REVIEW", "INFO"]
Decision = Literal["ELIGIBLE", "REVIEW", "BLOCKED"]
Language = Literal["en", "kn", "hi"]


class LineItemRaw(BaseModel):
    model_config = ConfigDict(extra="ignore")
    description: str | None = None
    quantity: str | None = None
    unit_price: str | None = None
    line_total: str | None = None


class TaxLineRaw(BaseModel):
    model_config = ConfigDict(extra="ignore")
    label: str | None = None
    rate: str | None = None
    amount: str | None = None


class ExtractionRaw(BaseModel):
    """What Sarvam (or a pre-extracted fixture) returns: raw strings, never computed numbers."""

    model_config = ConfigDict(extra="ignore")
    language: str | None = None
    vendor_name: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    due_date: str | None = None
    line_items: list[LineItemRaw] = Field(default_factory=list)
    subtotal: str | None = None
    tax_lines: list[TaxLineRaw] = Field(default_factory=list)
    tax_inclusive: bool | None = None
    stated_total: str | None = None
    amount_in_words: str | None = None
    bank_account: str | None = None
    ifsc: str | None = None
    notes: str | None = None
    field_confidence: dict[str, float] = Field(default_factory=dict)


class Finding(BaseModel):
    code: str
    severity: Severity
    evidence: dict = Field(default_factory=dict)
    matched_invoice_id: str | None = None


# ---- API payloads ---------------------------------------------------------


class SessionRequest(BaseModel):
    pin: str


class SessionResponse(BaseModel):
    token: str
    operator_id: str
    expires_at: int


class ApproveRequest(BaseModel):
    snapshot_hash: str


class ResolveFindingRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class BankChangeRequest(BaseModel):
    account_number: str = Field(min_length=9, max_length=40)
    ifsc: str = Field(min_length=11, max_length=11)
    account_holder_name: str | None = Field(default=None, max_length=200)
    confirmation_note: str = Field(min_length=5, max_length=500)  # how the change was confirmed with the firm


class RejectBankChangeRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class StructuredInvoiceRequest(BaseModel):
    batch_id: str | None = None
    extraction: ExtractionRaw


class AgentMessageRequest(BaseModel):
    batch_id: str
    text: str = Field(min_length=1, max_length=2000)
    language: Language = "en"
    invoice_id: str | None = None  # the bill open on screen, for "deduct 500 from this"
    speak: bool = False  # also return the reply as speech (the question was spoken)


class VendorCallResult(BaseModel):
    call_id: str = Field(min_length=1, max_length=64)
    outcome: str = Field(max_length=40)  # free text from Relay; normalised in the route
    summary: str | None = Field(default=None, max_length=1000)


class TTSRequest(BaseModel):
    kind: Literal["invoice", "proposal"]
    object_id: str
    language: Language = "en"


class ProviderEventRequest(BaseModel):
    transfer_id: str
    status: str
    status_code: str | None = None


class AgentToolCall(BaseModel):
    tool: str
    arguments: dict = Field(default_factory=dict)


class BulkProposalRequest(BaseModel):
    """Prepare (not approve, not execute) proposals for many bills at once."""
    scope: Literal["plan", "all_ready"] = "plan"
    cash_budget_paise: int | None = Field(default=None, ge=0)


class BulkApproveItem(BaseModel):
    proposal_id: str
    snapshot_hash: str


class BulkApproveRequest(BaseModel):
    """Approve many proposals at once. Each is still bound to the snapshot hash the operator saw."""
    items: list[BulkApproveItem] = Field(min_length=1, max_length=50)
    confirm_total_paise: int = Field(ge=0)


class BulkExecuteRequest(BaseModel):
    proposal_ids: list[str] = Field(min_length=1, max_length=50)
