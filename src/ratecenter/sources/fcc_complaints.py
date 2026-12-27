"""FCC unwanted-call complaints about one number, counted in the local corpus.

Loaded by `sync` from the FCC's own export, so nothing is transmitted. The
corpus goes back to 2014, and a number is reassigned in less time than that:
the count over the last year is given beside the whole.
"""

from __future__ import annotations

SOURCE_NAME = "fcc_complaints"


def lookup_local(warehouse, npa: str, nxx: str, xxxx: str) -> dict:
    """Complaint fields for one number; empty when the corpus is not loaded."""
    profile = warehouse.complaint_profile(npa, nxx, xxxx) if warehouse is not None else None
    if profile is None:
        return {}
    last = profile["last_seen"]
    return {
        "fcc_complaint_count": profile["complaints"],
        "fcc_complaint_recent": profile["recent_complaints"],
        "fcc_last_complaint": last.isoformat() if last else None,
        "fcc_complaints_as_of": profile["as_of"].isoformat(),
        "fcc_complaint_block_numbers": profile["block_numbers_complained"],
        "fcc_callback_count": profile["seen_as_advertiser"],
    }
