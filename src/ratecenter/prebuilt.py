"""Fetch a warehouse somebody else already built.

A first `sync` is twenty minutes of downloads and a deliberately slow crawl.
The project's own workflow does that on a schedule and publishes the result,
so a new install can start from a finished warehouse instead.

What that asks you to trust is worth being exact about. The checksum
published beside the file proves the download arrived intact; it does not
prove what is in it. The contents are public bulk data that `sync` will
rebuild from the publishers themselves, and every table is replaced the next
time its dataset is synced -- so a prebuilt warehouse is a head start, not a
dependency.

An existing warehouse is never replaced without `--force`. It holds things a
download cannot give back: the operator's own history of RMD snapshots, the
FTC complaint window accumulated so far, and the record of which enforcement
documents have been read.
"""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import duckdb
import httpx

from ratecenter.exceptions import BulkFetchError
from ratecenter.http_client import create_client
from ratecenter.warehouse import SCHEMA_VERSION, Warehouse

logger = logging.getLogger(__name__)

DEFAULT_URL = (
    "https://github.com/elchacal801/ratecenter/releases/download/"
    "warehouse-latest/telecom.duckdb.gz"
)
_CHUNK = 1 << 20


async def fetch_prebuilt(
    target: Path,
    *,
    url: str = DEFAULT_URL,
    force: bool = False,
    on_progress: Callable[[str], None] | None = None,
) -> dict:
    """Download, verify, unpack, and install a prebuilt warehouse at `target`."""
    target = Path(target).expanduser()
    if target.exists() and not force:
        raise BulkFetchError(
            "prebuilt",
            f"{target} already exists. It holds history a download cannot restore "
            "(RMD snapshots, the FTC complaint window); pass --force to replace it, "
            "or run a plain `sync` to refresh it in place",
        )

    def say(msg: str) -> None:
        logger.info(msg)
        if on_progress:
            on_progress(msg)

    target.parent.mkdir(parents=True, exist_ok=True)
    archive = target.with_name(target.name + ".download")
    unpacked = target.with_name(target.name + ".unpacked")
    try:
        async with create_client() as client:
            say("prebuilt: reading published checksum")
            expected = await _expected_digest(client, url)
            say("prebuilt: downloading")
            actual, size = await _download(client, url, archive, say)
        if actual != expected:
            raise BulkFetchError(
                "prebuilt",
                f"checksum mismatch: published {expected[:16]}…, received {actual[:16]}…. "
                "Nothing was installed",
            )

        say("prebuilt: unpacking")
        with gzip.open(archive, "rb") as src, unpacked.open("wb") as dst:
            shutil.copyfileobj(src, dst, _CHUNK)
        summary = _inspect(unpacked)
        _bring_up_to_date(unpacked)
        os.replace(unpacked, target)
    except (OSError, EOFError, gzip.BadGzipFile) as exc:
        raise BulkFetchError("prebuilt", f"could not unpack the download: {exc}") from exc
    finally:
        archive.unlink(missing_ok=True)
        unpacked.unlink(missing_ok=True)

    summary |= {"url": url, "sha256": actual, "download_bytes": size, "path": str(target)}
    return summary


async def _expected_digest(client: httpx.AsyncClient, url: str) -> str:
    """The digest from `<url>.sha256`. No checksum, no install."""
    try:
        resp = await client.get(url + ".sha256")
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise BulkFetchError(
            "prebuilt",
            f"no checksum at {url}.sha256 ({exc}); refusing to install an unverified "
            "download. Build the warehouse with a plain `sync` instead",
        ) from exc
    token = resp.text.split()[0].strip().lower() if resp.text.split() else ""
    if len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
        raise BulkFetchError("prebuilt", f"{url}.sha256 does not contain a SHA-256 digest")
    return token


async def _download(
    client: httpx.AsyncClient, url: str, dest: Path, say: Callable[[str], None]
) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    try:
        async with client.stream("GET", url, timeout=httpx.Timeout(30.0, read=120.0)) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            with dest.open("wb") as handle:
                next_report = 0
                async for chunk in resp.aiter_bytes(_CHUNK):
                    handle.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                    if size >= next_report:
                        of = f" of {total / 1e6:.0f}" if total else ""
                        say(f"prebuilt: downloading {size / 1e6:.0f}{of} MB")
                        next_report = size + 20 * _CHUNK
    except httpx.HTTPError as exc:
        raise BulkFetchError("prebuilt", f"download failed for {url}: {exc}") from exc
    return digest.hexdigest(), size


def _bring_up_to_date(path: Path) -> None:
    """Migrate a warehouse published by an earlier version, before it is used.

    Everything after this opens the file read-only, and a migration runs only
    when it is opened to be written to.
    """
    with Warehouse(path, read_only=True) as wh:
        built = wh.query("SELECT value FROM warehouse_meta WHERE key = 'schema_version'")
    if built and int(built[0]["value"]) < SCHEMA_VERSION:
        with Warehouse(path) as wh:
            wh.query("CHECKPOINT")


def _inspect(path: Path) -> dict:
    """Open what was unpacked and say what is in it, or refuse it."""
    try:
        con = duckdb.connect(str(path), read_only=True)
    except duckdb.Error as exc:
        raise BulkFetchError("prebuilt", f"the download is not a DuckDB database: {exc}") from exc
    try:
        try:
            blocks = con.execute("SELECT count(*) FROM blocks").fetchone()[0]
            rows = con.execute(
                "SELECT source, max(fetched_at), arg_max(row_count, fetched_at) FROM sync_log "
                "WHERE status IN ('ok', 'unchanged') GROUP BY source ORDER BY source"
            ).fetchall()
        except duckdb.Error as exc:
            raise BulkFetchError("prebuilt", f"the download is not a warehouse: {exc}") from exc
    finally:
        con.close()
    if not blocks:
        raise BulkFetchError("prebuilt", "the downloaded warehouse holds no block data")
    return {
        "datasets": [
            {"source": source, "fetched_at": fetched, "row_count": count}
            for source, fetched, count in rows
        ]
    }
