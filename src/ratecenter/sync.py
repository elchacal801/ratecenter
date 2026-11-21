"""Orchestration for `ratecenter sync`.

Each dataset is fetched, normalized, and loaded independently: one failing
source never aborts the others, and every attempt lands in `sync_log`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from time import perf_counter

from ratecenter.bulk import DATASETS, DEFAULT_DATASETS, Payload
from ratecenter.exceptions import BulkError, BulkFetchError
from ratecenter.http_client import create_client
from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

DEFAULT_MAX_AGE_DAYS = 30


@dataclass
class SyncOutcome:
    """What happened to one dataset during a sync run."""

    source: str
    status: str
    url: str | None = None
    row_count: int | None = None
    error: str | None = None
    duration_ms: int | None = None
    source_as_of: date | None = None
    column_map: dict[str, str] = field(default_factory=dict)
    unmapped: list[str] = field(default_factory=list)
    detail: str | None = None


def resolve_sources(requested: list[str] | None) -> list[str]:
    """Expand and validate --source values (repeatable and comma-tolerant).

    An empty selection means the default set, not everything: `lcg_prefixes`
    crawls a free community service a few hundred times and is opted into by
    name or by `--source all`.
    """
    if not requested:
        return list(DEFAULT_DATASETS)
    names: list[str] = []
    for item in requested:
        names.extend(part.strip() for part in item.split(",") if part.strip())
    if "all" in names:
        return list(DATASETS)
    unknown = [n for n in names if n not in DATASETS]
    if unknown:
        raise ValueError(
            f"unknown source(s): {', '.join(unknown)}. Available: {', '.join(DATASETS)}"
        )
    seen: dict[str, None] = {}
    for name in names:
        seen.setdefault(name, None)
    return list(seen)


async def sync_datasets(
    wh: Warehouse,
    sources: list[str],
    *,
    force: bool = False,
    dry_run: bool = False,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    on_progress: Callable[[str], None] | None = None,
    from_file: Path | None = None,
    discover: bool = True,
) -> list[SyncOutcome]:
    """Fetch and load each dataset.

    `from_file` loads one dataset from a copy on disk instead of downloading
    it, for a publisher that will not serve an automated client -- the RMD
    export sits behind a host that answers 403 to anything that is not a
    browser. It applies to exactly one source, because a file cannot be
    ambiguous about which dataset it is.
    """
    if from_file is not None and len(sources) != 1:
        raise ValueError(
            "--from-file loads a single dataset; name exactly one --source "
            f"(got {len(sources)}: {', '.join(sources) or 'none'})"
        )

    outcomes: list[SyncOutcome] = []

    def progress(msg: str) -> None:
        logger.info(msg)
        if on_progress:
            on_progress(msg)

    async with create_client() as client:
        for name in sources:
            module = DATASETS[name]
            started = perf_counter()

            if not force and not dry_run:
                last = wh.last_sync(name)
                # A dataset that accumulates daily says so itself; a monthly
                # threshold would leave it a month behind.
                age_limit = min(max_age_days, getattr(module, "MAX_AGE_DAYS", max_age_days))
                if last and not last.is_stale(age_limit):
                    age = last.age_days or 0
                    progress(f"{name}: fresh ({age:.1f}d old), skipping")
                    outcomes.append(
                        SyncOutcome(
                            source=name,
                            status="skipped_fresh",
                            url=last.url,
                            row_count=last.row_count,
                            detail=f"last synced {age:.1f}d ago",
                        )
                    )
                    continue

            try:
                if from_file is not None:
                    path = Path(from_file).expanduser()
                    if not path.is_file():
                        raise BulkFetchError(name, f"no such file: {path}")
                    progress(f"{name}: reading {path}")
                    content = path.read_bytes()
                    if not content.strip():
                        raise BulkFetchError(name, f"{path} is empty")
                    # The URL recorded in sync_log says where the data came
                    # from, and a local load has to be as traceable as a
                    # download when the case file is read back.
                    url = path.resolve().as_uri()
                    payload = Payload(url=url, content=content, download_bytes=len(content))
                else:
                    progress(f"{name}: resolving download URL")
                    url = await module.resolve_url(client)

                    progress(f"{name}: downloading")
                    # A dataset that reads published documents needs to know
                    # what has already been read, so it is handed the warehouse
                    # and whether discovery was asked for. Everything else keeps
                    # the two-argument protocol it has always had.
                    if getattr(module, "ACCEPTS_CONTEXT", False):
                        payload = await module.fetch_payload(
                            client, url, warehouse=wh, discover=discover
                        )
                    else:
                        payload = await module.fetch_payload(client, url)
                digest = payload.content_hash

                if not force and not dry_run and digest == wh.last_content_hash(name):
                    progress(f"{name}: content unchanged since last sync, skipping load")
                    wh.record_sync(
                        name,
                        url=url,
                        row_count=wh.table_count(module.TABLE),
                        content_hash=digest,
                        status="unchanged",
                        bytes_downloaded=payload.download_bytes,
                        duration_ms=int((perf_counter() - started) * 1000),
                    )
                    outcomes.append(
                        SyncOutcome(
                            source=name,
                            status="unchanged",
                            url=url,
                            row_count=wh.table_count(module.TABLE),
                            duration_ms=int((perf_counter() - started) * 1000),
                            detail="content hash matched previous sync",
                        )
                    )
                    continue

                progress(f"{name}: {'mapping columns' if dry_run else 'loading'}")
                result = module.load(wh, payload, dry_run=dry_run)
                elapsed = int((perf_counter() - started) * 1000)

                if dry_run:
                    outcomes.append(
                        SyncOutcome(
                            source=name,
                            status="dry_run",
                            url=url,
                            duration_ms=elapsed,
                            source_as_of=result.source_as_of,
                            column_map=result.column_map,
                            unmapped=result.unmapped,
                            detail=f"{payload.download_bytes:,} bytes fetched, nothing written",
                        )
                    )
                    continue

                wh.record_sync(
                    name,
                    url=url,
                    row_count=result.row_count,
                    content_hash=digest,
                    status="ok",
                    bytes_downloaded=payload.download_bytes,
                    duration_ms=elapsed,
                    source_as_of=result.source_as_of,
                    column_map=result.column_map,
                    unmapped_columns=result.unmapped,
                )
                outcomes.append(
                    SyncOutcome(
                        source=name,
                        status="ok",
                        url=url,
                        row_count=result.row_count,
                        duration_ms=elapsed,
                        source_as_of=result.source_as_of,
                        column_map=result.column_map,
                        unmapped=result.unmapped,
                    )
                )
                progress(f"{name}: loaded {result.row_count:,} rows")

            except (BulkError, Exception) as exc:  # noqa: B014 - BulkError is explicit
                elapsed = int((perf_counter() - started) * 1000)
                logger.exception("%s: sync failed", name)
                if not dry_run:
                    wh.record_sync(
                        name,
                        url=locals().get("url"),
                        row_count=None,
                        content_hash=None,
                        status="failed",
                        duration_ms=elapsed,
                        error=str(exc),
                    )
                outcomes.append(
                    SyncOutcome(
                        source=name,
                        status="failed",
                        url=locals().get("url"),
                        error=str(exc),
                        duration_ms=elapsed,
                    )
                )

    return outcomes
