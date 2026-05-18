"""Pydantic models for phone number enrichment results."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel


class BusinessListing(BaseModel):
    name: str
    address: str | None = None
    source_url: str | None = None


class PhoneEnrichment(BaseModel):
    e164: str
    npa: str
    nxx: str
    block: str

    # phonenumbers library (local, always available)
    pn_carrier: str | None = None
    pn_geo_description: str | None = None
    pn_timezones: list[str] | None = None
    pn_number_type: str | None = None

    # Rate center (from LCG)
    rate_center: str | None = None
    rate_center_state: str | None = None
    rate_center_coords: tuple[float, float] | None = None
    lata: str | None = None

    # Block/carrier info (from Telcodata or LCG)
    block_ocn: str | None = None
    block_carrier: str | None = None
    block_type: Literal["CLEC", "WIRELESS", "ILEC", "IPES", "RESELLER"] | None = None
    block_assign_date: date | None = None
    block_frn: str | None = None
    block_rmd_id: str | None = None

    # FTC Do Not Call complaints
    ftc_complaint_count: int | None = None
    ftc_first_complaint: str | None = None
    ftc_last_complaint: str | None = None
    ftc_subjects: list[str] | None = None

    # NumVerify validation
    numverify_valid: bool | None = None
    numverify_carrier: str | None = None
    numverify_line_type: str | None = None
    numverify_location: str | None = None

    # IPQS phone intelligence
    ipqs_fraud_score: int | None = None
    ipqs_active: bool | None = None
    ipqs_voip: bool | None = None
    ipqs_prepaid: bool | None = None
    ipqs_recent_abuse: bool | None = None
    ipqs_leaked: bool | None = None
    ipqs_risk_level: str | None = None

    # Current carrier (from Twilio)
    current_carrier: str | None = None
    line_type: str | None = None
    cnam: str | None = None

    # Spam reputation (from RoboKiller)
    spam_reputation: Literal["negative", "neutral", "positive", "unknown"] = "unknown"
    spam_total_calls: int | None = None
    spam_last_seen: date | None = None
    spam_user_reports: int | None = None

    # Business listings (from web search)
    business_listings: list[BusinessListing] = []

    # Metadata
    sources_consulted: list[str] = []
    sources_failed: list[str] = []
    fetched_at: datetime
