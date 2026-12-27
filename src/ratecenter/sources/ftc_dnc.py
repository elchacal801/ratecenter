"""FTC Do Not Call complaints about one number, counted in the local corpus.

This used to ask the FTC's API about the number. The API has no such
question: it accepts a `phone_number` parameter and ignores it, answering
with the newest complaints about anyone, so every lookup reported the size of
a page as the subject's complaint count -- and sent the subject's number to
do it. The parser also read `created_date` where the API writes
`created-date`, so no date was ever reported.

The count now comes from `ftc_complaints` in the warehouse
(`sync --source ftc_complaints`). Nothing is transmitted, and the answer
carries the window of dates it was counted in.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

SOURCE_NAME = "ftc_dnc"


def is_available(warehouse=None) -> bool:
    """True when a warehouse holds any part of the complaint corpus."""
    if warehouse is None:
        return False
    try:
        return warehouse.has_data("ftc_complaints")
    except Exception:
        logger.exception("Could not check the FTC complaint corpus")
        return False


def lookup_local(warehouse, npa: str, nxx: str, xxxx: str) -> dict:
    """Complaint fields for one number, or a skip when the corpus is absent."""
    profile = warehouse.ftc_profile(npa, nxx, xxxx) if warehouse is not None else None
    if profile is None:
        return {
            "_skipped": True,
            "_reason": "FTC complaint corpus not synced (sync --source ftc_complaints)",
        }

    result: dict = {
        "ftc_complaint_count": profile["complaints"],
        "ftc_complaint_recent": profile["recent_complaints"],
        "ftc_window_start": profile["window_start"].isoformat(),
        "ftc_window_end": profile["window_end"].isoformat(),
        "_provenance": "warehouse:ftc_complaints",
    }
    if profile["complaints"]:
        result["ftc_first_complaint"] = profile["first_seen"].isoformat()
        result["ftc_last_complaint"] = profile["last_seen"].isoformat()
        if profile["subjects"]:
            result["ftc_subjects"] = profile["subjects"]
    return result
