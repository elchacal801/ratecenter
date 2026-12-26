"""Bulk dataset ingest — download, normalize, and load into the warehouse.

One module per dataset, mirroring the layout of `sources/`. Each exposes
NAME, TABLE, resolve_url(), and load(); orchestration lives in `sync.py`.
"""

from __future__ import annotations

import hashlib
import io
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import date

import httpx

from ratecenter.exceptions import BulkFetchError
from ratecenter.http_client import fetch

logger = logging.getLogger(__name__)


@dataclass
class Payload:
    """Bytes fetched for one dataset, after any archive extraction."""

    url: str
    content: bytes
    member_name: str | None = None
    download_bytes: int = 0

    @property
    def content_hash(self) -> str:
        """Hash the extracted member, not the archive.

        ZIP metadata changes on every republish even when the data is
        identical, so hashing the archive would defeat the unchanged check.
        """
        return hashlib.sha256(self.content).hexdigest()


@dataclass
class LoadResult:
    """Outcome of loading a payload into the warehouse."""

    row_count: int
    column_map: dict[str, str] = field(default_factory=dict)
    unmapped: list[str] = field(default_factory=list)
    source_as_of: date | None = None


async def download(client: httpx.AsyncClient, url: str, dataset: str) -> bytes:
    """Fetch a bulk file into memory."""
    try:
        resp = await fetch(client, url)
    except Exception as exc:
        raise BulkFetchError(dataset, f"download failed for {url}: {exc}") from exc
    logger.info("%s: downloaded %s (%d bytes)", dataset, url, len(resp.content))
    return resp.content


def extract_single_member(data: bytes, dataset: str) -> tuple[str, bytes]:
    """Extract the sole member of a ZIP held in memory.

    The archive never touches disk.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            if not names:
                raise BulkFetchError(dataset, "archive contains no files")
            if len(names) > 1:
                logger.warning(
                    "%s: archive has %d members, using %r", dataset, len(names), names[0]
                )
            return names[0], zf.read(names[0])
    except zipfile.BadZipFile as exc:
        raise BulkFetchError(dataset, f"not a valid ZIP archive: {exc}") from exc


from ratecenter.bulk import (  # noqa: E402
    cnac_cocodes,
    disposable_numbers,
    fcc_499,
    fcc_complaints,
    fcc_enforcement,
    fcc_rmd,
    ftc_complaints,
    lcg_prefixes,
    nanpa_5xx,
    nanpa_blocks,
    nanpa_cocodes,
    nanpa_npas,
)

DATASETS = {
    nanpa_blocks.NAME: nanpa_blocks,
    nanpa_cocodes.NAME: nanpa_cocodes,
    cnac_cocodes.NAME: cnac_cocodes,
    nanpa_5xx.NAME: nanpa_5xx,
    nanpa_npas.NAME: nanpa_npas,
    fcc_rmd.NAME: fcc_rmd,
    fcc_499.NAME: fcc_499,
    fcc_complaints.NAME: fcc_complaints,
    ftc_complaints.NAME: ftc_complaints,
    disposable_numbers.NAME: disposable_numbers,
    lcg_prefixes.NAME: lcg_prefixes,
    fcc_enforcement.NAME: fcc_enforcement,
}

# Datasets a bare `sync` runs. Everything here is a single bulk file, from a
# government publisher, from the numbering administrator for Canada, or, for
# `disposable_numbers`, from a company that publishes its list for this use.
#
# `lcg_prefixes` is deliberately excluded: it is hundreds of requests against a
# free community service, so it has to be asked for by name (or with
# `--source all`) rather than happening to anyone who types sync.
#
# `fcc_enforcement` is excluded for a different reason: it reads published
# orders rather than a dataset, and a document whose layout is not understood
# is a hard failure by design. That belongs in a deliberate run, not in the
# routine refresh of the bulk files.
#
# `ftc_complaints` needs an API key and is a few hundred to a thousand
# requests, so it is asked for by name too.
_NOT_BY_DEFAULT = (lcg_prefixes.NAME, fcc_enforcement.NAME, ftc_complaints.NAME)
DEFAULT_DATASETS = tuple(n for n in DATASETS if n not in _NOT_BY_DEFAULT)

__all__ = [
    "DATASETS",
    "DEFAULT_DATASETS",
    "LoadResult",
    "Payload",
    "cnac_cocodes",
    "disposable_numbers",
    "download",
    "extract_single_member",
    "fcc_499",
    "fcc_complaints",
    "fcc_enforcement",
    "fcc_rmd",
    "ftc_complaints",
    "lcg_prefixes",
    "nanpa_5xx",
    "nanpa_blocks",
    "nanpa_cocodes",
    "nanpa_npas",
]
