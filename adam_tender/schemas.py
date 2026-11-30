"""Pydantic v2 models for every agent output (BUILD_SPEC section 5)."""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


# ---- Agent 1: Tender Scout -------------------------------------------------
class Tender(BaseModel):
    tender_ref: str | None = None
    title_en: str
    title_ar: str | None = None
    buyer_name: str
    buyer_type: Literal["government", "university", "tvtc", "school", "private", "other"]
    source: str
    source_url: str | None = None
    published_date: date | None = None
    questions_deadline: date | None = None
    submission_deadline: date | None = None
    opening_date: date | None = None
    document_fee_sar: float | None = None
    bid_bond_required: bool | None = None
    bid_bond_percent: float | None = None
    location_city: str | None = None
    contact_name: str | None = None
    contact_email: str | None = None
    contact_phone: str | None = None
    requested_items: list[str] = Field(default_factory=list)
    raw_text_excerpt: str = ""
    language: Literal["ar", "en", "mixed"] = "en"
    notes: str | None = None


class TenderList(BaseModel):
    tenders: list[Tender]
    searched_sources: list[str]
    search_date: date


# ---- Agent 2: Buyer & Tender Verifier --------------------------------------
class BuyerVerification(BaseModel):
    tender_ref: str | None = None
    buyer_name: str
    matched_known_buyer: str | None = None
    official_domain: str | None = None
    contact_domain_ok: bool | None = None
    found_on_official_source: bool | None = None
    deadline_ok: bool
    red_flags: list[str] = Field(default_factory=list)
    trust_level: Literal["verified", "likely", "unverified", "suspicious"]
    recommendation: Literal["proceed", "proceed_with_caution", "stop"]
    evidence: list[str] = Field(default_factory=list)


# ---- Agent 3: Product Fit Matcher ------------------------------------------
class LineMatch(BaseModel):
    requested_item: str
    quantity: int | None = None
    ttecks_product_id: str | None = None
    ttecks_product_name: str | None = None
    match_level: Literal["full", "partial", "none"]
    match_score: int = Field(ge=0, le=100)
    gaps: list[str] = Field(default_factory=list)
    required_customization: list[str] = Field(default_factory=list)
    brand_name_spec_risk: bool = False


class FitReport(BaseModel):
    tender_ref: str | None = None
    lines: list[LineMatch]
    coverage_percent: float
    overall_fit: Literal["strong", "moderate", "weak"]
    questions_for_ttecks: list[str] = Field(default_factory=list)


# ---- Agent 4: Compliance & Eligibility Officer -----------------------------
class Requirement(BaseModel):
    rule_id: str
    description: str
    applies: bool
    status: Literal["met", "not_met", "unknown", "not_applicable"]
    action_needed: str | None = None
    owner: Literal["ADAM", "TTECKS", "SAUDI_PARTNER", "BUYER"] | None = None
    blocking: bool


class ComplianceReport(BaseModel):
    tender_ref: str | None = None
    bidder_route: Literal["ADAM_DIRECT", "SAUDI_PARTNER", "ADAM_KSA_ENTITY", "NOT_ELIGIBLE"]
    route_reason: str
    requirements: list[Requirement]
    blocking_issues: list[str] = Field(default_factory=list)
    documents_to_prepare: list[str] = Field(default_factory=list)
    local_content_impact: str
    electrical_notes: str


# ---- Agent 5: Pricing Analyst ----------------------------------------------
class PriceLine(BaseModel):
    ttecks_product_id: str
    description: str
    quantity: int
    ttecks_unit_cost_usd: float | None = None
    landed_unit_cost_sar: float | None = None
    unit_price_sar_ex_vat: float | None = None
    line_total_sar_ex_vat: float | None = None
    status: Literal["priced", "NEEDS_TTECKS_QUOTE"]


class PriceQuote(BaseModel):
    tender_ref: str | None = None
    currency: Literal["SAR"] = "SAR"
    lines: list[PriceLine]
    services_sar: float
    subtotal_sar_ex_vat: float | None = None
    vat_sar: float | None = None
    total_sar_inc_vat: float | None = None
    adam_gross_margin_sar: float | None = None
    adam_gross_margin_percent: float | None = None
    partner_commission_sar: float | None = None
    bid_bond_amount_sar: float | None = None
    assumptions: list[str] = Field(default_factory=list)
    missing_costs: list[str] = Field(default_factory=list)
    complete: bool


# ---- Agent 6: Proposal Writer ----------------------------------------------
class ProposalDraft(BaseModel):
    tender_ref: str | None = None
    cover_letter_md: str
    technical_proposal_md: str
    financial_proposal_md: str
    compliance_matrix_md: str
    arabic_summary_md: str | None = None
    placeholders: list[str] = Field(default_factory=list)
    attachments_needed: list[str] = Field(default_factory=list)


# ---- Agent 7: Bid Manager --------------------------------------------------
class GoNoGoMemo(BaseModel):
    tender_ref: str | None = None
    recommendation: Literal["GO", "GO_WITH_CONDITIONS", "NO_GO"]
    score: int = Field(ge=0, le=100)
    scorecard: dict[str, int]
    reasons: list[str] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    consistency_errors: list[str] = Field(default_factory=list)
    deadline_summary: str
    next_human_steps: list[str] = Field(default_factory=list)
