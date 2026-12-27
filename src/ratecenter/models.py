"""Pydantic models for phone number enrichment results."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel


class Disclosure(BaseModel):
    """One identifier transmitted to one third party, and when.

    Looking a number up online tells somebody else that you are interested in
    it, so the output has to show exactly who saw what. Warehouse joins never
    appear here — they disclose nothing.

    `identifier_type` matters as much as the value: a prefix lookup transmits
    only NPA-NXX, which is not the subject's number.
    """

    party: str
    identifier: str
    identifier_type: str  # "e164" | "npa_nxx" | "thousands_block"
    at: datetime
    purpose: str | None = None
    cost_usd: float | None = None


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
    # The switch serving the prefix, and the incumbent whose rate centre it
    # sits in. Neither is in a NANPA bulk file; both arrive with `lata` from
    # LocalCallingGuide, per prefix or from the warehouse crawl. `switch_clli`
    # is what a served-by comparison needs when a number has been ported: the
    # block assignee says who was given the code, the CLLI says which switch
    # answers for it now.
    switch_clli: str | None = None
    ilec_ocn: str | None = None

    # Block/carrier info (from Telcodata or LCG)
    block_ocn: str | None = None
    block_carrier: str | None = None
    # Not a Literal: Telcodata publishes types beyond the canonical five (PCS,
    # cellular variants), and an unmapped value is preserved rather than dropped.
    block_type: str | None = None
    block_assign_date: date | None = None
    block_frn: str | None = None
    block_rmd_id: str | None = None

    # Corporate entity behind the block's OCN/FRN (warehouse: RMD + Form 499)
    provider_entity: str | None = None
    provider_dba: str | None = None
    provider_parent: str | None = None
    provider_address: str | None = None
    provider_foreign: bool | None = None
    provider_foreign_country: str | None = None
    # The RMD export has no government-action column, so this is inferred from
    # the provider disappearing between two observed exports (see
    # warehouse.record_rmd_snapshot). None until two have been seen: with one
    # export a disappearance is undetectable, and "we never looked twice" must
    # not read as "clean".
    provider_enforcement: bool | None = None
    # What was actually observed, in words. A removal follows an FCC order but
    # can also be a re-filing, merger, or exit, so the record carries the
    # observation rather than a conclusion.
    provider_enforcement_basis: str | None = None
    provider_rmd_removed_at: datetime | None = None
    provider_rmd_first_seen: datetime | None = None
    # Published FCC orders naming this provider, each traceable to a document
    # and a page. Populated from the enforcement PDFs; empty when the only
    # evidence is a disappearance between RMD exports.
    provider_enforcement_actions: list[dict] = []
    # True when the only thing on record is a single removal and the provider
    # is in the current export again: the FCC took it out and let it back in.
    # A second removal, or a cease-and-desist, is not answered by that.
    provider_reinstated: bool | None = None
    provider_call_role: str | None = None
    # "frn" (direct join, reliable) | "ocn_name" (same company name) |
    # "ocn_declared_name" (a name the filer gives as its own) | None
    provider_resolution: str | None = None
    provider_declared_name: str | None = None
    # How many registered companies carry the name a carrier was matched on.
    # Above one, the entity shown is the most recently updated of them.
    provider_same_name_filers: int | None = None

    # Other filers registered with the same contact phone. A corporate family
    # usually, a company that filed again under a new name sometimes, and a
    # shared lawyer or compliance firm now and then: an observation, not scored.
    provider_related_count: int | None = None
    provider_related_filers: list[str] = []
    # Those among them, and those already gone, that an order or the export
    # says something about.
    provider_related_on_record: list[str] = []

    # Additional entity detail available from the same join
    provider_stir_shaken: str | None = None
    provider_comm_type: str | None = None
    provider_agent: str | None = None
    provider_frn: str | None = None
    provider_rmd_id: str | None = None
    provider_filer_499_id: str | None = None

    # The area code itself, from NANPA's NPA database. Covers every member of
    # the numbering plan, including the Caribbean and Pacific ones the CO code
    # files do not.
    npa_country: str | None = None
    npa_location: str | None = None
    npa_service: str | None = None
    npa_in_service: bool | None = None

    # FTC Do Not Call complaints
    ftc_complaint_count: int | None = None
    # In the last 30 days of the window below, which may itself be shorter.
    ftc_complaint_recent: int | None = None
    ftc_first_complaint: str | None = None
    ftc_last_complaint: str | None = None
    ftc_subjects: list[str] | None = None
    # The span of complaint dates the count above was taken over. The corpus
    # is accumulated a day at a time, so a count is a count within a window,
    # and a zero is only as meaningful as the window is long.
    ftc_window_start: str | None = None
    ftc_window_end: str | None = None

    # FCC unwanted-call complaints naming this number as the caller. The corpus
    # goes back to 2014, so the count over the last 365 days is given beside
    # the whole, and `fcc_complaints_as_of` is the day both end on. A caller ID
    # can be faked: a complaint names the number shown, not whoever called.
    fcc_complaint_count: int | None = None
    fcc_complaint_recent: int | None = None
    fcc_last_complaint: str | None = None
    fcc_complaints_as_of: str | None = None
    # How many numbers in the same thousands block are complained about, this
    # one included, and how many complaints give this one as the callback.
    fcc_complaint_block_numbers: int | None = None
    fcc_callback_count: int | None = None

    # On a published list of numbers that show incoming texts to anyone. None
    # means the list was not synced. The day is when a site last showed it: an
    # old one describes whoever held the number before.
    disposable_listed: bool | None = None
    disposable_last_seen: str | None = None
    # How many numbers in the same thousands block are on that list. A block
    # full of them says who rents from it, and nothing certain about this one.
    disposable_in_block: int | None = None

    # Matches in the watchlist the operator supplied, and entries for other
    # numbers in the same thousands block. Reported, never scored.
    watchlist_matches: list[dict[str, str]] = []
    watchlist_nearby: list[dict[str, str]] = []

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
    # Twilio line_status package: is the line actually live
    line_status: str | None = None
    # Twilio sim_swap package: when the SIM behind a mobile number last changed
    sim_swap_last_date: str | None = None
    sim_swap_period: str | None = None
    sim_swap_in_period: bool | None = None
    # Which Lookup packages actually returned data, for cost and case-file
    # defensibility (a package can be requested and refused).
    twilio_packages: list[str] = []
    # Twilio sms_pumping_risk package (free in North America)
    sms_pumping_risk_score: int | None = None
    sms_pumping_carrier_risk: str | None = None
    sms_pumping_number_blocked: bool | None = None

    # Telnyx LRN dip — the switch actually serving the number today
    lrn: str | None = None
    ported: bool | None = None
    ported_date: str | None = None
    current_spid: str | None = None
    current_spid_carrier: str | None = None

    # What each paid dip actually cost, per source, for the case file
    lookup_costs: dict[str, float] = {}

    # Spam reputation (from RoboKiller)
    spam_reputation: Literal["negative", "neutral", "positive", "unknown"] = "unknown"
    spam_total_calls: int | None = None
    spam_last_seen: date | None = None
    spam_user_reports: int | None = None

    # Business listings (from web search)
    business_listings: list[BusinessListing] = []

    # Dual scoring (see scoring.py). These are independent axes: fraud looks
    # for evidence of abuse, synthetic-identity for evidence of deliberate
    # cleanliness. Neither is the inverse of the other.
    fraud_score: dict | None = None
    synthetic_identity_score: dict | None = None

    # Metadata
    sources_consulted: list[str] = []
    sources_failed: list[str] = []
    # Sources that declined for a known, explainable reason (a Canadian number
    # without NPAC approval, a prefix nobody agreed to look up online). Distinct from a
    # failure: the analyst needs to see why, not just that it is absent.
    sources_skipped: dict[str, str] = {}
    # Every identifier that left the box, to whom, and when.
    disclosures: list[Disclosure] = []
    # field name -> where the value came from, e.g. "warehouse:blocks" or
    # "network:telcodata". Case work needs to show whether a value was a local
    # join or a live third-party fetch.
    data_provenance: dict[str, str] = {}
    fetched_at: datetime
