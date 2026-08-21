"""Orchestration for `phonenum-osint sync`.

Each dataset is fetched, normalized, and loaded independently: one failing
source never aborts the others, and every attempt lands in `sync_log`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from time import perf_counter
from typing import Callable

from phonenum_osint.bulk import DATASETS, DEFAULT_DATASETS
from phonenum_osint.exceptions import BulkError
from phonenum_osint.http_client import create_client
from phonenum_osint.warehouse import Warehouse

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
) -> list[SyncOutcome]:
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
                if last and not last.is_stale(max_age_days):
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
                progress(f"{name}: resolving download URL")
                url = await module.resolve_url(client)

                progress(f"{name}: downloading")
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
