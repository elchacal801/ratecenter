"""CLI interface using typer + rich."""

from __future__ import annotations

import asyncio
import csv
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from ratecenter import paths
from ratecenter.analysis import (
    open_investigation_warehouse,
    run_block_investigation,
    run_warehouse_correlation,
)
from ratecenter.bulk import DATASETS
from ratecenter.bulk import fcc_enforcement_discovery as discovery
from ratecenter.bulk.fcc_enforcement import (
    ACTIONS,
    load_cease_and_desist,
    load_file,
    read_manifest,
)
from ratecenter.bulk.fcc_enforcement import (
    Document as EnforcementDocument,
)
from ratecenter.bulk.rate_center_coords import load_from_file as load_coords
from ratecenter.cache import ResponseCache
from ratecenter.config import get_config
from ratecenter.deep_scan import run_deep_scan
from ratecenter.enricher import (
    ALL_SOURCES,
    DEFAULT_SOURCES,
    DISCLOSING_SOURCES,
    enrich_batch,
    parse_phone,
)
from ratecenter.exceptions import BulkFetchError
from ratecenter.graph import build_graph, write_graph
from ratecenter.http_client import create_client
from ratecenter.llm import client_from_config as llm_client_from_config
from ratecenter.scoring import parse_claimed_location, score_record
from ratecenter.sync import DEFAULT_MAX_AGE_DAYS, resolve_sources, sync_datasets
from ratecenter.twilio_sample import twilio_sample_from_scan
from ratecenter.verify import (
    load_candidates,
    project_cost,
    select_by_band,
    summarize,
    verify_targets,
)
from ratecenter.warehouse import Warehouse
from ratecenter.watchlist import Watchlist, WatchlistError, annotate
from ratecenter.watchlist import load as load_watchlist

app = typer.Typer(
    name="ratecenter",
    help="Offline telecom intelligence for US and Canadian phone numbers.",
)
console = Console(stderr=True)


@app.callback()
def main() -> None:
    """ratecenter: offline telecom intelligence for US and Canadian phone numbers."""


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_time=False, show_path=False)],
    )


def _default_output(suffix: str) -> str:
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return f"enriched_{ts}.{suffix}"


def _write_csv(jsonl_path: Path, csv_path: Path) -> None:
    """Flatten JSONL to CSV with proper escaping."""
    rows: list[dict] = []
    with open(jsonl_path) as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))

    if not rows:
        return

    flat_rows: list[dict] = []
    for row in rows:
        flat = {k: v for k, v in row.items() if k not in ("business_listings", "rate_center_coords")}

        # Flatten business listings
        listings = row.get("business_listings", [])
        flat["business_listings"] = " | ".join(
            bl.get("name", "") for bl in listings
        ) if listings else ""

        # Split coords
        coords = row.get("rate_center_coords")
        if isinstance(coords, (list, tuple)) and len(coords) == 2:
            flat["rate_center_lat"] = coords[0]
            flat["rate_center_lon"] = coords[1]
        else:
            flat["rate_center_lat"] = None
            flat["rate_center_lon"] = None

        for field in ("watchlist_matches", "watchlist_nearby"):
            flat[field] = " | ".join(
                " ".join(entry.values()) for entry in row.get(field) or []
            )

        # Flatten list fields
        for list_field in ("sources_consulted", "sources_failed", "pn_timezones", "ftc_subjects"):
            val = flat.get(list_field)
            if isinstance(val, list):
                flat[list_field] = " | ".join(str(v) for v in val)

        flat_rows.append(flat)

    fieldnames = list(flat_rows[0].keys())
    with open(csv_path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_MINIMAL)
        writer.writeheader()
        writer.writerows(flat_rows)


def _band_cell(score: dict | None) -> str:
    """Render a score as 'value band', coloured by band.

    A score with nothing evaluated is shown as 'n/a' rather than a confident
    zero: unmeasured is not the same finding as clean.
    """
    if not score:
        return "-"
    if not score.get("coverage", {}).get("signals_evaluated"):
        return "[dim]n/a[/]"
    colour = {"high": "red", "medium": "yellow"}.get(score["band"], "green")
    covered = score["coverage"]
    return (
        f"[{colour}]{score['score']} {score['band'][:3]}[/]"
        f"[dim] {covered['signals_evaluated']}/{covered['signals_total']}[/]"
    )


def _print_summary(results: list[dict]) -> None:
    """Print a rich summary table."""
    table = Table(title="Enrichment Summary")
    table.add_column("Number", style="cyan")
    table.add_column("Rate Center", style="green")
    table.add_column("State")
    table.add_column("Carrier")
    table.add_column("Type")
    table.add_column("Spam", style="red")
    table.add_column("IPQS Risk")
    table.add_column("FTC", style="yellow")
    table.add_column("Fraud", justify="right")
    table.add_column("Synth", justify="right")
    table.add_column("Sources", style="dim")

    for r in results:
        spam = r.get("spam_reputation", "unknown")
        spam_style = {"negative": "[red]negative[/]", "positive": "[green]positive[/]"}.get(
            spam, spam
        )
        ipqs_risk = r.get("ipqs_risk_level", "-") or "-"
        ipqs_style = {"high": "[red]high[/]", "medium": "[yellow]medium[/]"}.get(
            ipqs_risk, ipqs_risk
        )
        ftc_count = r.get("ftc_complaint_count")
        ftc_str = str(ftc_count) if ftc_count is not None else "-"

        ok = len(r.get("sources_consulted", []))
        failed = len(r.get("sources_failed", []))
        sources_str = f"{ok - failed}/{ok}"

        table.add_row(
            r.get("e164", ""),
            r.get("rate_center", "-"),
            r.get("rate_center_state", "-"),
            r.get("block_carrier", "-") or r.get("current_carrier", "-"),
            r.get("block_type", "-") or r.get("pn_number_type", "-") or "-",
            spam_style,
            ipqs_style,
            ftc_str,
            _band_cell(r.get("fraud_score")),
            _band_cell(r.get("synthetic_identity_score")),
            sources_str,
        )

    console.print(table)


def _print_warehouse_status(db_path: Path, max_age_days: int) -> None:
    """Show bulk-data freshness alongside the cache status."""
    db_path = Path(db_path).expanduser()
    console.print("[bold]Warehouse (local bulk data)[/]")
    if not db_path.exists():
        console.print(f"  DB file: [yellow]{db_path} (not created — run 'sync')[/]")
        console.print()
        return

    size_mb = db_path.stat().st_size / (1024 * 1024)
    console.print(f"  DB file: [green]{db_path}[/] ({size_mb:,.1f} MB)")

    table = Table(title="Bulk Datasets")
    table.add_column("Source", style="cyan")
    table.add_column("Rows", justify="right")
    table.add_column("Last sync")
    table.add_column("Age")
    table.add_column("Data as-of")
    table.add_column("Status")

    with Warehouse(db_path, read_only=True) as wh:
        for name, module in DATASETS.items():
            status = wh.last_sync(name)
            rows = wh.table_count(module.TABLE)
            if status is None:
                table.add_row(name, f"{rows:,}" if rows else "-", "-", "-", "-", "[yellow]never synced[/]")
                continue
            age = status.age_days or 0.0
            stale = status.is_stale(max_age_days)
            table.add_row(
                name,
                f"{rows:,}",
                status.fetched_at.strftime("%Y-%m-%d %H:%M") if status.fetched_at else "-",
                f"[yellow]{age:.1f}d[/]" if stale else f"{age:.1f}d",
                str(status.source_as_of) if status.source_as_of else "-",
                "[yellow]stale[/]" if stale else "[green]fresh[/]",
            )

        snapshots = wh.rmd_snapshot_count()

    console.print(table)
    # The enforcement signal needs two observations before it can say anything,
    # so the count is worth surfacing rather than leaving the analyst to wonder
    # why provider_enforcement is always unmeasured.
    if snapshots >= 2:
        console.print(
            f"  RMD exports observed: [green]{snapshots}[/] "
            "— provider_enforcement is live (see 'rmd-changes')"
        )
    elif snapshots == 1:
        console.print(
            "  RMD exports observed: [yellow]1[/] — two are needed before a "
            "provider's disappearance can be detected"
        )
    console.print()


@app.command()
def config(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show all config values"),
) -> None:
    """Show current configuration and API key status."""
    cfg = get_config()

    console.print("[bold]ratecenter configuration[/]\n")

    # Config file status
    config_path = paths.config_dir() / "config.toml"
    if config_path.exists():
        console.print(f"  Config file: [green]{config_path}[/]")
    else:
        console.print(f"  Config file: [dim]{config_path} (not found, using defaults)[/]")

    console.print(f"  Cache dir:   {cfg.cache.dir}")
    console.print(f"  Cache TTL:   {cfg.cache.ttl_days} days")
    console.print(f"  Concurrency: {cfg.default_concurrency}")
    console.print()

    _print_warehouse_status(cfg.warehouse.db_path, cfg.warehouse.max_age_days)

    # API key status
    table = Table(title="Data Sources")
    table.add_column("Source", style="cyan")
    table.add_column("Type")
    table.add_column("Auth")
    table.add_column("Status")
    table.add_column("Free Tier")

    table.add_row("phonenumbers", "local", "none", "[green]available[/]", "unlimited")
    table.add_row(
        "LocalCallingGuide", "warehouse + API", "none", "[green]available[/]", "unlimited"
    )
    table.add_row(
        "Telcodata", "warehouse + scrape", "none", "[green]available[/]", "unlimited"
    )
    table.add_row(
        "FTC DNC", "warehouse (sync)", "Data.gov key",
        "[green]configured[/]" if cfg.sources.ftc.is_available() else "[yellow]no key[/]",
        "unlimited",
    )
    table.add_row(
        "NumVerify", "API", "API key",
        "[green]configured[/]" if cfg.sources.numverify.is_available() else "[yellow]no key[/]",
        "100/month",
    )
    table.add_row(
        "IPQS", "API", "API key",
        "[green]configured[/]" if cfg.sources.ipqs.is_available() else "[yellow]no key[/]",
        "5,000/month",
    )
    est_cost = cfg.sources.twilio.cost_for()
    unpriced = cfg.sources.twilio.unpriced()
    cost_note = f"basic free, ~${est_cost:.3f}/lookup"
    if unpriced:
        cost_note += f" + {', '.join(unpriced)} (no published rate)"
    table.add_row(
        "Twilio", "API", "SID + token",
        "[green]configured[/]" if cfg.sources.twilio.is_available() else "[yellow]no key[/]",
        cost_note,
    )
    table.add_row("RoboKiller", "scrape", "none", "[green]available[/]", "rate-limited")
    table.add_row("Web Search", "scrape", "none", "[green]available[/]", "rate-limited")

    console.print(table)

    if verbose:
        console.print()
        console.print("[bold]Twilio packages requested:[/]")
        console.print(f"  {', '.join(cfg.sources.twilio.packages)}")
        console.print(
            "  [dim]line_status and sim_swap are entitlement-gated; if the account "
            "is not approved they are dropped and the lookup retried.[/]"
        )
        console.print()
        console.print("[bold]Rate limits:[/]")
        console.print(f"  Default:    {cfg.rate_limits.default_interval}s")
        console.print(f"  RoboKiller: {cfg.rate_limits.robokiller_interval}s")


def _sync_prebuilt(target: Path, url: str | None, force: bool) -> None:
    from ratecenter.exceptions import BulkError
    from ratecenter.prebuilt import DEFAULT_URL, fetch_prebuilt

    url = url or DEFAULT_URL
    console.print("[bold]Fetching a prebuilt warehouse[/]")
    console.print(f"  From: {url}")
    console.print(f"  To:   {target}\n")
    with Progress(
        SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console
    ) as progress:
        task = progress.add_task("Starting...", total=None)
        try:
            summary = asyncio.run(
                fetch_prebuilt(
                    target,
                    url=url,
                    force=force,
                    on_progress=lambda msg: progress.update(task, description=msg),
                )
            )
        except BulkError as exc:
            progress.stop()
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from exc
        progress.update(task, description="Installed")

    table = Table(title="Prebuilt warehouse")
    table.add_column("Dataset", style="cyan")
    table.add_column("Rows", justify="right")
    table.add_column("Built")
    for d in summary["datasets"]:
        rows = f"{d['row_count']:,}" if d["row_count"] is not None else "-"
        table.add_row(d["source"], rows, str(d["fetched_at"])[:16])
    console.print(table)
    console.print(f"\nSHA-256 {summary['sha256']}")
    console.print(
        "Verified against the published checksum. Run [bold]ratecenter sync[/] "
        "whenever you want it rebuilt from the publishers directly."
    )


@app.command()
def sync(
    sources: list[str] | None = typer.Option(
        None,
        "--source",
        "-s",
        help="Dataset to sync (repeatable, comma-tolerant). Default: the bulk "
        "government files. Use 'all', or name it, to include lcg_prefixes.",
    ),
    force: bool = typer.Option(False, "--force", help="Re-download and reload regardless of freshness"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Fetch and map columns, report the plan, write nothing"
    ),
    db_path: Path | None = typer.Option(None, "--db-path", help="DuckDB warehouse path"),
    from_file: Path | None = typer.Option(
        None,
        "--from-file",
        help="Load a single named --source from this file instead of downloading it",
    ),
    discover: bool = typer.Option(
        True,
        "--discover/--no-discover",
        help="For fcc_enforcement: also walk for newly released documents",
    ),
    tolerate: list[str] | None = typer.Option(
        None,
        "--tolerate",
        help="A source whose failure is reported but does not fail the command "
        "(repeatable). Its existing data is left in place. For a scheduled "
        "build, where one publisher refusing must not cost the rest.",
    ),
    prebuilt: bool = typer.Option(
        False,
        "--prebuilt",
        help="Download the project's published warehouse instead of building one. "
        "Refuses to replace an existing warehouse without --force.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Download NANPA/FCC bulk data into the local DuckDB warehouse.

    `--prebuilt` fetches a finished warehouse the project's workflow built
    and published, verified against the checksum published beside it. It is
    a head start: every table is replaced the next time its dataset syncs.

    `--from-file` loads one dataset from a copy on disk, for a publisher that
    will not serve an automated client: the RMD export is reached through a
    host that answers anything other than a browser with 403, so a hand-saved
    copy needs a way in. It takes exactly one --source, and the file it read
    is recorded in sync_log the way a download URL would be.
    """
    _setup_logging(verbose)
    cfg = get_config()

    try:
        selected = resolve_sources(sources)
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc

    resolved_db = Path(db_path or cfg.warehouse.db_path).expanduser()
    if prebuilt:
        if sources or from_file or dry_run:
            console.print(
                "[red]--prebuilt downloads a whole warehouse; it does not combine "
                "with --source, --from-file, or --dry-run[/]"
            )
            raise typer.Exit(1)
        _sync_prebuilt(resolved_db, cfg.warehouse.prebuilt_url, force)
        return
    console.print("[bold]Syncing bulk telecom data[/]")
    console.print(f"  Warehouse: {resolved_db}")
    console.print(f"  Sources:   {', '.join(selected)}")
    console.print(f"  Max age:   {cfg.warehouse.max_age_days} days (use --force to override)")
    if "lcg_prefixes" in selected:
        console.print(
            "  [yellow]lcg_prefixes crawls localcallingguide.com by area code "
            "(~350 requests, ~10 min). It is a free community service; do not "
            "run this more often than monthly.[/]"
        )
    if dry_run:
        console.print("  [yellow]Dry run: files are fetched and mapped, nothing is written[/]")
    console.print()

    with Warehouse(resolved_db) as wh, Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("Syncing...", total=None)

        def on_progress(msg: str) -> None:
            progress.update(task, description=msg)

        outcomes = asyncio.run(
            sync_datasets(
                wh,
                selected,
                force=force,
                dry_run=dry_run,
                max_age_days=cfg.warehouse.max_age_days or DEFAULT_MAX_AGE_DAYS,
                on_progress=on_progress,
                from_file=from_file,
                discover=discover,
            )
        )
        progress.update(task, completed=True, description="Sync complete")

    console.print()
    table = Table(title="Sync Results")
    table.add_column("Source", style="cyan")
    table.add_column("Status")
    table.add_column("Rows", justify="right")
    table.add_column("Time", justify="right")
    table.add_column("Detail", style="dim")

    styles = {
        "ok": "[green]ok[/]",
        "unchanged": "[green]unchanged[/]",
        "skipped_fresh": "[dim]skipped (fresh)[/]",
        "dry_run": "[yellow]dry run[/]",
        "failed": "[red]failed[/]",
    }
    for outcome in outcomes:
        detail = outcome.error or outcome.detail or ""
        if outcome.unmapped:
            detail = f"{detail} | unmapped: {', '.join(outcome.unmapped[:4])}".strip(" |")
        table.add_row(
            outcome.source,
            styles.get(outcome.status, outcome.status),
            f"{outcome.row_count:,}" if outcome.row_count is not None else "-",
            f"{outcome.duration_ms / 1000:.1f}s" if outcome.duration_ms else "-",
            detail[:70],
        )
    console.print(table)

    if dry_run:
        for outcome in outcomes:
            if not outcome.column_map:
                continue
            console.print(f"\n[bold]{outcome.source}[/] column mapping ({outcome.url}):")
            for target, header in outcome.column_map.items():
                console.print(f"  {target:24} <- {header!r}")
            if outcome.unmapped:
                console.print(f"  [yellow]unmapped:[/] {', '.join(outcome.unmapped)}")

    tolerated = {part.strip() for item in tolerate or [] for part in item.split(",")}
    failed = [o for o in outcomes if o.status == "failed"]
    forgiven = [o for o in failed if o.source in tolerated]
    fatal = [o for o in failed if o.source not in tolerated]
    for outcome in failed:
        # The table truncates the reason; the reason is the instruction.
        console.print(f"\n[red]{outcome.error}[/]")
    if forgiven:
        console.print(
            f"\n[yellow]{len(forgiven)} tolerated source(s) failed and kept whatever "
            f"data they already had: {', '.join(o.source for o in forgiven)}[/]"
        )
    if fatal:
        console.print(
            f"\n[red]{len(fatal)} source(s) failed: {', '.join(o.source for o in fatal)}[/]"
        )
        raise typer.Exit(1)

    console.print(f"\n[green]Warehouse ready at {resolved_db}[/]")


@app.command("import-coords")
def import_coords(
    files: list[Path] = typer.Argument(
        ..., help="Coordinate file(s): NPA-NXX + lat/lon, or place name + state + lat/lon"
    ),
    source_name: str | None = typer.Option(
        None, "--source-name", help="Label recorded on every row (default: the file name)"
    ),
    db_path: Path | None = typer.Option(None, "--db-path", help="DuckDB warehouse path"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Load analyst-supplied rate-centre coordinates into the warehouse.

    Neither NANPA bulk file carries coordinates, so without this the
    geographic-inconsistency signal -- a candidate claiming Denver whose number
    sits in a New York rate centre -- reports itself as an uncollected input.
    Nothing is fetched; the files come from wherever you sourced them.
    """
    _setup_logging(verbose)
    cfg = get_config()
    resolved_db = Path(db_path or cfg.warehouse.db_path).expanduser()

    if source_name and len(files) > 1:
        console.print("[red]--source-name applies to a single file; load them one at a time[/]")
        raise typer.Exit(1)

    table = Table(title="Rate-centre coordinates loaded")
    table.add_column("File", style="cyan")
    table.add_column("Rows", justify="right")
    table.add_column("Prefix-keyed", justify="right")
    table.add_column("Place-keyed", justify="right")
    table.add_column("Skipped", justify="right")

    failures: list[str] = []
    with Warehouse(resolved_db) as wh:
        for path in files:
            try:
                summary = load_coords(wh, path, source_label=source_name)
            except Exception as exc:
                # One malformed file must not discard what the others loaded.
                failures.append(f"{path.name}: {exc}")
                continue
            table.add_row(
                summary["source"],
                f"{summary['rows']:,}",
                f"{summary['prefix_keyed']:,}",
                f"{summary['place_keyed']:,}",
                f"{summary['skipped']:,}",
            )
            if summary["unmapped"]:
                console.print(
                    f"  [dim]{summary['source']}: unmapped columns "
                    f"{', '.join(summary['unmapped'][:6])}[/]"
                )

    console.print(table)
    for failure in failures:
        console.print(f"[red]{failure}[/]")
    if failures:
        raise typer.Exit(1)
    console.print(f"\n[green]Coordinates stored in {resolved_db}[/]")


@app.command("discover-enforcement")
def discover_enforcement(
    year: int | None = typer.Option(
        None, "--year", help="Publication year to walk (default: the current one)"
    ),
    prefix: str = typer.Option(
        "DA", "--prefix", help="Document series: DA (bureau) or FCC (Commission)"
    ),
    start: int | None = typer.Option(
        None, "--from", help="First document number (default: after the last one seen)"
    ),
    limit: int | None = typer.Option(
        None, "--limit", help="Stop after fetching this many documents"
    ),
    classify: str = typer.Option(
        "keywords",
        "--classify",
        help="keywords (free, offline after fetch) or llm (opt-in, costs money)",
    ),
    do_import: bool = typer.Option(
        False, "--import", help="Import what classification confirms as enforcement"
    ),
    db_path: Path | None = typer.Option(None, "--db-path", help="DuckDB warehouse path"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Find FCC enforcement documents the manifest does not list yet.

    There is no index to read: the FCC pages that list new releases answer
    automated clients with 403. Documents themselves are served by number, so
    this walks numbers upward from the last one already seen and keeps what
    mentions robocalls.

    `--classify keywords` is free and decides only whether a document is worth
    a human's attention. `--classify llm` additionally asks a model what each
    candidate is and reads recipients out of documents that name them in prose;
    it needs an API key, costs money, and is never applied to an appendix --
    those are extracted deterministically against an exact key.

    Nothing about a subject is sent anywhere. The input is a published
    government document.
    """
    _setup_logging(verbose)
    cfg = get_config()
    resolved_db = Path(db_path) if db_path else cfg.warehouse.db_path

    if classify not in ("keywords", "llm"):
        console.print(f"[red]--classify must be 'keywords' or 'llm', not {classify!r}[/]")
        raise typer.Exit(2)

    llm = None
    if classify == "llm":
        llm = llm_client_from_config(cfg)
        if not llm.is_available():
            console.print(
                "[red]--classify llm needs an API key: set ANTHROPIC_API_KEY or "
                "[sources.anthropic] api_key in config.toml[/]"
            )
            raise typer.Exit(2)

    resolved_year = year or datetime.now(UTC).year

    async def run() -> dict:
        found: list = []
        stopped: str | None = None
        with Warehouse(resolved_db) as wh:
            first = start
            if first is None:
                last_seen = wh.last_enforcement_document(prefix, resolved_year)
                first = last_seen + 1 if last_seen else 1
            console.print(
                f"Walking {prefix}-{resolved_year % 100:02d} document numbers from "
                f"{first}, classification: {classify}"
            )
            async with create_client() as client:
                try:
                    await discovery.walk(
                        client, prefix=prefix, year=resolved_year, start=first,
                        limit=limit, on_progress=found.append,
                    )
                except BulkFetchError as exc:
                    # Everything read before this is still worth recording.
                    stopped = str(exc)
                relevant = [c for c in found if c.is_relevant]
                imported = 0
                for candidate in relevant:
                    if llm is not None:
                        try:
                            await discovery.classify(candidate, llm, client)
                        except Exception as exc:
                            console.print(
                                f"  [yellow]{candidate.document_id}: classification "
                                f"failed ({exc})[/]"
                            )
                            discovery.record(wh, candidate, status="classification_failed")
                            continue
                    rows = 0
                    if do_import and candidate.classification == "enforcement":
                        try:
                            rows = discovery.import_candidate(wh, candidate)
                            imported += rows
                        except Exception as exc:
                            console.print(
                                f"  [yellow]{candidate.document_id}: import failed ({exc})[/]"
                            )
                            discovery.record(wh, candidate, status="import_failed")
                            continue
                    discovery.record(
                        wh, candidate, rows_imported=rows,
                        status="imported" if rows else "seen",
                    )
                # Every document that was fetched is recorded, so the next walk
                # starts past it rather than paying for it again.
                for candidate in found:
                    if candidate not in relevant:
                        discovery.record(wh, candidate, status="not_relevant")
        return {"found": found, "imported": imported, "stopped": stopped}

    result = asyncio.run(run())
    found = result["found"]
    relevant = [c for c in found if c.is_relevant]

    table = Table(title="Enforcement documents discovered")
    table.add_column("Document", style="cyan")
    table.add_column("Matched")
    table.add_column("Class")
    table.add_column("Action")
    table.add_column("Named", justify="right")
    for candidate in relevant:
        table.add_row(
            candidate.document_id,
            ", ".join(candidate.matched_keywords[:2]) or "-",
            candidate.classification,
            candidate.action or "-",
            str(len(candidate.recipients)),
        )
    if relevant:
        console.print(table)
    console.print()
    console.print(
        f"{len(found)} document(s) released, {len(relevant)} about robocalls, "
        f"{result['imported']:,} row(s) imported."
    )
    if llm is not None:
        cost = llm.usage.cost(
            cfg.sources.anthropic.input_cost_per_mtok,
            cfg.sources.anthropic.output_cost_per_mtok,
        )
        console.print(
            f"Model: {llm.usage.calls} call(s), {llm.usage.input_tokens:,} in / "
            f"{llm.usage.output_tokens:,} out, about ${cost:.2f}."
        )
    if relevant and not do_import:
        console.print(
            "[dim]Nothing was imported. Re-run with --import to load what "
            "classification confirms.[/]"
        )
    if result["stopped"]:
        console.print(
            f"\n[red]The walk stopped early: {result['stopped']}[/]\n"
            "What was read is recorded; run the same command again to resume."
        )
        raise typer.Exit(1)


@app.command("import-enforcement")
def import_enforcement(
    files: list[Path] | None = typer.Argument(
        None, help="FCC notice file(s) to import (.txt preferred, .pdf works)"
    ),
    letters: bool | None = typer.Option(
        None,
        "--letters/--no-letters",
        help="Also load the shipped cease-and-desist recipient list. "
        "On by default when no files are given.",
    ),
    document_id: str | None = typer.Option(
        None, "--document-id", help="FCC document number (default: the file stem)"
    ),
    action: str = typer.Option(
        "removal",
        "--action",
        help="removal | cease_and_desist | blocking_order | other",
    ),
    action_date: str | None = typer.Option(
        None, "--date", help="Date of the order, YYYY-MM-DD"
    ),
    expected_rows: int | None = typer.Option(
        None,
        "--expect",
        help="Provider count the notice states. Extraction below half of it fails.",
    ),
    db_path: Path | None = typer.Option(None, "--db-path", help="DuckDB warehouse path"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Import FCC enforcement notices from downloaded files.

    Prefer the .txt rendering: every FCC document publishes one alongside the
    PDF, and text needs no layout reconstruction and no pdfplumber. The URL is
    derivable from the document number --
    docs.fcc.gov/public/attachments/<DOC>A1.txt.

    The orders that remove a provider from the Robocall Mitigation Database are
    published only as PDF appendices to public notices. Importing them gives
    `provider_enforcement` a dated, attributable basis, and reaches back before
    the warehouse started taking RMD snapshots.

    Matching a document to its manifest entry is by document ID, so
    `DA-25-737A1.txt` picks up that notice's action, date, and expected row
    count automatically. Anything not in the manifest needs the flags.

    Run with no arguments to load the shipped cease-and-desist recipient list,
    transcribed from the FCC's own index. Those letters carry no RMD filing ID
    and no FRN, so they can only ever match on company name, and they say so.
    """
    _setup_logging(verbose)
    cfg = get_config()
    resolved_db = Path(db_path or cfg.warehouse.db_path).expanduser()

    if action not in ACTIONS:
        console.print(f"[red]--action must be one of: {', '.join(ACTIONS)}[/]")
        raise typer.Exit(1)
    if document_id and len(files) > 1:
        console.print("[red]--document-id names a single file; import them one at a time[/]")
        raise typer.Exit(1)

    files = files or []
    include_letters = letters if letters is not None else not files
    if not files and not include_letters:
        console.print("[red]Nothing to do: give a file, or allow --letters[/]")
        raise typer.Exit(1)

    manifest = {d.document_id.upper(): d for d in read_manifest()}
    table = Table(title="FCC enforcement notices imported")
    table.add_column("Document", style="cyan")
    table.add_column("Action")
    table.add_column("Date")
    table.add_column("Providers", justify="right")
    table.add_column("Identified", justify="right")
    table.add_column("Format")

    failures: list[str] = []
    with Warehouse(resolved_db) as wh:
        if include_letters:
            try:
                summary = load_cease_and_desist(wh)
                table.add_row(
                    "cease-and-desist index",
                    "cease_and_desist",
                    f"{summary['notices']} notices",
                    f"{summary['rows']:,}",
                    "0",
                    "curated",
                )
            except Exception as exc:
                failures.append(f"cease-and-desist list: {exc}")

        for path in files:
            key = (document_id or path.stem).upper()
            known = manifest.get(key)
            if known:
                console.print(f"  [dim]{path.name}: matched manifest entry {known.document_id}[/]")
            document = known or EnforcementDocument(
                document_id=document_id or path.stem,
                action=action,
                action_date=_parse_iso_date(action_date),
                title=None,
                url=None,
                expected_rows=expected_rows,
            )
            try:
                summary = load_file(wh, path, document)
            except Exception as exc:
                # A document whose layout is not understood must not take the
                # others down with it.
                failures.append(f"{path.name}: {exc}")
                continue
            table.add_row(
                summary["document_id"],
                summary["action"],
                str(summary["action_date"]) if summary["action_date"] else "-",
                f"{summary['rows']:,}",
                f"{summary['identified']:,}",
                summary["format"],
            )

    console.print(table)
    for failure in failures:
        console.print(f"[red]{failure}[/]")
    if failures:
        raise typer.Exit(1)
    console.print(
        "\n[green]Imported.[/] Providers named in these notices now carry "
        "provider_enforcement with the document and page that named them."
    )


def _parse_iso_date(raw: str | None):
    from datetime import datetime as _dt

    if not raw:
        return None
    try:
        return _dt.strptime(raw.strip(), "%Y-%m-%d").date()
    except ValueError:
        console.print(f"[yellow]Could not parse --date {raw!r}; recording without one[/]")
        return None


@app.command("rmd-changes")
def rmd_changes(
    limit: int = typer.Option(50, "--limit", "-n", help="Rows to show per section"),
    output: Path | None = typer.Option(None, "--output", "-o", help="Write JSON here"),
    db_path: Path | None = typer.Option(None, "--db-path", help="DuckDB warehouse path"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Show which providers entered or left the Robocall Mitigation Database.

    The FCC publishes removal orders as PDF appendices, but a removed provider
    also just stops appearing in the RMD export. Every `sync` of `fcc_rmd`
    records which FRNs were present, so comparing the two most recent exports
    surfaces removals with nothing scraped.

    A removal follows an FCC order but can also be a re-filing, a merger, or an
    exit. This lists what was observed; the inference is yours.
    """
    _setup_logging(verbose)
    cfg = get_config()
    resolved_db = Path(db_path or cfg.warehouse.db_path).expanduser()

    with Warehouse(resolved_db) as wh:
        changes = wh.rmd_changes(limit=limit)

    if not changes["comparable"]:
        console.print(
            f"[yellow]{changes['snapshots']} RMD export(s) observed.[/] Two are "
            "needed before a disappearance can be detected."
        )
        console.print(
            "[dim]Run `ratecenter sync --source fcc_rmd` periodically; the "
            "signal fills itself in from the second export onward.[/]"
        )
        raise typer.Exit(0)

    console.print(
        f"[bold]RMD changes[/] between {str(changes['previous_at'])[:19]} "
        f"({changes['previous_rows']:,} filings) and "
        f"{str(changes['current_at'])[:19]} ({changes['current_rows']:,} filings)"
    )
    console.print(f"  {changes['snapshots']} export(s) observed in total\n")

    if changes["removed"]:
        table = Table(title=f"Removed ({len(changes['removed'])})", title_style="red")
        table.add_column("Provider", style="cyan")
        table.add_column("FRN")
        table.add_column("First seen")
        table.add_column("Last seen")
        for row in changes["removed"]:
            table.add_row(
                (row["business_name"] or "?")[:48],
                row["frn"] or "-",
                str(row["first_seen"])[:10],
                str(row["last_seen"])[:10],
            )
        console.print(table)
    else:
        console.print("[green]No providers removed between these two exports.[/]")

    if changes["added"]:
        table = Table(title=f"Added ({len(changes['added'])})")
        table.add_column("Provider", style="cyan")
        table.add_column("FRN")
        for row in changes["added"]:
            table.add_row((row["business_name"] or "?")[:48], row["frn"] or "-")
        console.print(table)

    if output:
        payload = {
            **{k: str(v) for k, v in changes.items() if k.endswith("_at")},
            "snapshots": changes["snapshots"],
            "removed": [
                {k: str(v) if k.endswith("seen") else v for k, v in row.items()}
                for row in changes["removed"]
            ],
            "added": [
                {k: str(v) if k.endswith("seen") else v for k, v in row.items()}
                for row in changes["added"]
            ],
        }
        output.write_text(json.dumps(payload, indent=2))
        console.print(f"\n[green]Written to {output}[/]")


@app.command()
def enrich(
    input_file: Path | None = typer.Option(None, "--input", "-i", help="Newline-delimited phone numbers"),
    number: str | None = typer.Option(None, "--number", "-n", help="Single phone number to enrich"),
    output: Path | None = typer.Option(None, "--output", "-o", help="Output JSONL path"),
    fmt: str = typer.Option("jsonl", "--format", "-f", help="Output format: jsonl, json, csv"),
    sources: str | None = typer.Option(None, "--source", "-s", help="Comma-separated sources to use"),
    no_twilio: bool = typer.Option(False, "--no-twilio", help="Skip Twilio lookup"),
    no_scrape: bool = typer.Option(False, "--no-scrape", help="Skip all scraped sources"),
    allow_network: bool = typer.Option(
        False,
        "--allow-network",
        help="Opt in to sources that transmit the subject's number off-box. "
        "Without it only local joins and prefix-level lookups run.",
    ),
    claimed_location: str | None = typer.Option(
        None,
        "--claimed-location",
        help="Where the subject claims to be: 'lat,lon', a ZIP, or 'Denver, CO'. "
        "Enables the geographic-inconsistency signal.",
    ),
    watchlist: Path | None = typer.Option(
        None,
        "--watchlist",
        help="CSV of numbers you already know about, with a 'number' column and optionally "
        "label, source, confidence, date, url, notes. Matched locally and never stored",
    ),
    cache_dir: Path | None = typer.Option(None, "--cache-dir", help="Cache directory"),
    concurrency: int = typer.Option(5, "--concurrency", "-c", help="Max concurrent requests"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Enrich phone numbers with carrier, rate-center, spam, and business data."""
    _setup_logging(verbose)
    cfg = get_config()

    # Determine input numbers
    if number:
        numbers = [number]
    elif input_file:
        if not input_file.exists():
            console.print(f"[red]Input file not found: {input_file}[/]")
            raise typer.Exit(1)
        numbers = [line.strip() for line in input_file.read_text().splitlines() if line.strip()]
    else:
        console.print("[red]Provide --input FILE or --number NUMBER[/]")
        raise typer.Exit(1)

    if not numbers:
        console.print("[yellow]No phone numbers found.[/]")
        raise typer.Exit(0)

    # Parse source selection. Naming a source explicitly IS the opt-in, so
    # --source ipqs works without --allow-network; leaving it unset falls back
    # to the offline default rather than to everything.
    if sources:
        enabled_sources = {s.strip() for s in sources.split(",")}
        invalid = enabled_sources - set(ALL_SOURCES)
        if invalid:
            console.print(f"[red]Unknown sources: {', '.join(invalid)}[/]")
            console.print(f"[dim]Available: {', '.join(ALL_SOURCES)}[/]")
            raise typer.Exit(1)
    elif allow_network:
        enabled_sources = set(ALL_SOURCES)
    else:
        enabled_sources = set(DEFAULT_SOURCES)

    disclosing = sorted(enabled_sources & DISCLOSING_SOURCES)

    # Determine output path
    if output is None:
        ext = "csv" if fmt == "csv" else "jsonl" if fmt == "jsonl" else "json"
        output = Path(_default_output(ext))

    resolved_cache_dir = cache_dir or cfg.cache.dir
    known = _load_watchlist(watchlist)

    claimed = None
    if claimed_location:
        claimed = parse_claimed_location(claimed_location, cfg.scoring.gazetteer_path)
        if not claimed.is_resolved:
            console.print(
                f"[yellow]Could not resolve --claimed-location {claimed_location!r} to "
                "coordinates or a state; pass 'lat,lon' or set scoring.gazetteer_path. "
                "The geographic signals will be reported as missing.[/]"
            )

    console.print(f"[bold]Enriching {len(numbers)} phone number{'s' if len(numbers) != 1 else ''}...[/]")
    if sources:
        console.print(f"  Sources: {sources}")
    console.print(f"  Output: {output} ({fmt})")
    console.print(f"  Twilio: {'disabled' if no_twilio else 'enabled (if credentials set)'}")
    console.print(f"  Scraping: {'disabled' if no_scrape else 'enabled'}")
    if disclosing:
        console.print(
            f"  [yellow]Discloses the subject's number to:[/] {', '.join(disclosing)}"
        )
    else:
        console.print("  [green]Offline:[/] no source receives the subject's number")
    if claimed:
        console.print(f"  Claimed location: {claimed.raw} (resolved by {claimed.resolved_by})")
    console.print()

    cache = ResponseCache(resolved_cache_dir)
    scoring_warehouse = open_investigation_warehouse()
    all_results: list[dict] = []

    def on_result(enrichment) -> None:
        scores = score_record(
            enrichment,
            claimed_location=claimed,
            config=cfg.scoring,
            warehouse=scoring_warehouse,
        )
        enrichment.fraud_score = scores["fraud_score"]
        enrichment.synthetic_identity_score = scores["synthetic_identity_score"]
        if known is not None:
            annotate(enrichment, known)
        record = enrichment.model_dump(mode="json")
        all_results.append(record)
        # Write incrementally for JSONL
        if fmt == "jsonl":
            with open(output, "a") as f:
                f.write(json.dumps(record, default=str) + "\n")

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("Enriching...", total=None)

        results = asyncio.run(
            enrich_batch(
                numbers,
                cache,
                concurrency=concurrency,
                enable_twilio=not no_twilio,
                enable_scrape=not no_scrape,
                enabled_sources=enabled_sources,
                on_result=on_result,
            )
        )

        progress.update(task, completed=True, description=f"Done — {len(results)} numbers enriched")

    cache.close()
    if scoring_warehouse is not None:
        scoring_warehouse.close()

    # Write final output in requested format
    if fmt == "json":
        with open(output, "w") as f:
            json.dump(all_results, f, indent=2, default=str)
    elif fmt == "csv":
        # Write JSONL temp, then convert
        tmp_jsonl = output.with_suffix(".jsonl.tmp")
        with open(tmp_jsonl, "w") as f:
            for record in all_results:
                f.write(json.dumps(record, default=str) + "\n")
        _write_csv(tmp_jsonl, output)
        tmp_jsonl.unlink(missing_ok=True)

    console.print(f"\n[green]Written to {output}[/]")
    console.print()

    _print_watchlist_hits(all_results, known)
    _print_summary(all_results)


def _load_watchlist(path: Path | None) -> Watchlist | None:
    """The watchlist named on the command line, else the configured one."""
    path = path or get_config().watchlist
    if path is None:
        return None
    try:
        known = load_watchlist(path)
    except WatchlistError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    console.print(f"  Watchlist: {len(known)} number(s) from {path}, matched locally")
    return known


def _print_watchlist_hits(results: list[dict], known: Watchlist | None) -> None:
    if known is None:
        return
    rows = [
        (r["e164"], how, entry)
        for r in results
        for how, field in (("this number", "watchlist_matches"), ("same block", "watchlist_nearby"))
        for entry in r[field]
    ]
    if not rows:
        console.print(f"[dim]None of these is on the watchlist ({len(known)} numbers).[/]\n")
        return
    table = Table(title="On your watchlist", style="red")
    table.add_column("Number", style="cyan")
    table.add_column("Match")
    table.add_column("Listed number")
    table.add_column("What the list says")
    for e164, how, entry in rows:
        said = ", ".join(entry[k] for k in ("label", "source", "confidence", "date") if k in entry)
        table.add_row(e164, how, entry["number"], said or "-")
    console.print(table)
    console.print()


def _print_investigation_signals(report: dict) -> None:
    """Render the warehouse-derived correlation sections, strongest first."""
    signals = report.get("signals") or []
    if signals:
        table = Table(title="Correlation Signals (ranked)")
        table.add_column("Weight", justify="right")
        table.add_column("Signal", style="cyan")
        table.add_column("Key")
        table.add_column("Numbers", justify="right")
        table.add_column("Members", style="dim")
        for s in signals[:25]:
            style = "[red]" if s["signal"] in (
                "shared_block", "provider_enforcement", "watchlist_match"
            ) else ""
            close = "[/]" if style else ""
            members = ", ".join(s["numbers"][:4])
            if len(s["numbers"]) > 4:
                members += f" +{len(s['numbers']) - 4} more"
            table.add_row(
                str(s["weight"]),
                f"{style}{s['signal']}{close}",
                str(s["key"])[:46],
                str(s["number_count"]),
                members,
            )
        console.print(table)
        console.print(
            "[dim]A thousands block is 1,000 numbers under one carrier at one rate "
            "center — shared-block co-occurrence is the strongest signal here.[/]"
        )
        console.print()

    providers = report.get("providers") or []
    if providers:
        table = Table(title="Provider Entities (OCN → RMD → Form 499)")
        table.add_column("Number", style="cyan")
        table.add_column("Block")
        table.add_column("OCN")
        table.add_column("Entity", style="green")
        table.add_column("Parent")
        table.add_column("Role")
        table.add_column("Via", style="dim")
        for p in providers[:40]:
            table.add_row(
                p["e164"],
                p["block"],
                p["ocn"] or "-",
                (p["provider_entity"] or "-")[:30],
                (p["provider_parent"] or "-")[:26],
                p["provider_call_role"] or "-",
                p["provider_resolution"] or "unresolved",
            )
        console.print(table)
        console.print()

    enforcement = report.get("enforcement_providers") or []
    if enforcement:
        table = Table(title="Carriers With an FCC Enforcement Record", style="red")
        table.add_column("Carrier")
        table.add_column("Numbers", justify="right")
        table.add_column("What is on record")
        for e in enforcement:
            table.add_row(e["carrier"] or e["provider"], str(e["number_count"]), e["basis"])
        console.print(table)
        console.print()

    foreign = report.get("foreign_providers") or []
    if foreign:
        table = Table(title="Foreign Voice Service Providers", style="red")
        table.add_column("Provider")
        table.add_column("Country")
        table.add_column("Numbers", justify="right")
        for f in foreign:
            table.add_row(f["provider"], f["country"] or "-", str(f["number_count"]))
        console.print(table)
        console.print()

    gaps = report.get("stir_shaken_gaps") or []
    if gaps:
        table = Table(title="Incomplete STIR/SHAKEN Attestation")
        table.add_column("Provider")
        table.add_column("Implementation")
        table.add_column("Gateway")
        table.add_column("Numbers", justify="right")
        for g in gaps:
            table.add_row(
                g["provider"],
                (g["implementation"] or "-")[:44],
                "yes" if g.get("gateway") else "no",
                str(g["number_count"]),
            )
        console.print(table)
        console.print()

    coverage = report.get("coverage")
    if coverage:
        console.print(
            f"[bold]Coverage:[/] {coverage['blocks_matched']}/{coverage['targets']} "
            "numbers matched a thousands block in the bulk data"
        )
        if coverage["unmatched_numbers"]:
            console.print(
                f"  [yellow]No block record:[/] {', '.join(coverage['unmatched_numbers'][:8])}"
            )
        if coverage["provider_unresolved_numbers"]:
            console.print(
                f"  [yellow]No provider entity:[/] "
                f"{', '.join(coverage['provider_unresolved_numbers'][:8])}"
            )
        console.print()

    for note in report.get("notes") or []:
        console.print(f"[dim]Note: {note}[/]")
    if report.get("notes"):
        console.print()


@app.command()
def investigate(
    input_file: Path = typer.Option(..., "--input", "-i", help="Newline-delimited phone numbers"),
    output: Path | None = typer.Option(None, "--output", "-o", help="Output JSON report path"),
    watchlist: Path | None = typer.Option(
        None,
        "--watchlist",
        help="CSV of numbers you already know about, with a 'number' column and optionally "
        "label, source, confidence, date, url, notes. Matched locally and never stored",
    ),
    cache_dir: Path | None = typer.Option(None, "--cache-dir", help="Cache directory"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Investigate phone numbers for IOC correlation: block scans, carrier mapping, cross-references."""
    _setup_logging(verbose)
    cfg = get_config()

    if not input_file.exists():
        console.print(f"[red]Input file not found: {input_file}[/]")
        raise typer.Exit(1)

    raw_numbers = [line.strip() for line in input_file.read_text().splitlines() if line.strip()]
    targets: list[dict] = []
    for raw in raw_numbers:
        parsed = parse_phone(raw)
        if parsed is None:
            console.print(f"[yellow]Skipping invalid: {raw}[/]")
            continue
        e164, npa, nxx, xxxx = parsed
        targets.append({"e164": e164, "npa": npa, "nxx": nxx, "xxxx": xxxx})

    if not targets:
        console.print("[yellow]No valid phone numbers found.[/]")
        raise typer.Exit(0)

    if output is None:
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        output = Path(f"investigation_{ts}.json")

    known = _load_watchlist(watchlist)
    resolved_cache_dir = cache_dir or cfg.cache.dir
    cache = ResponseCache(resolved_cache_dir)

    from ratecenter.analysis import open_investigation_warehouse

    wh = open_investigation_warehouse()
    console.print(f"[bold]Investigating {len(targets)} numbers...[/]")
    if wh is not None:
        console.print(f"  [green]Warehouse:[/] {cfg.warehouse.db_path} (offline, exact joins)")
        console.print("  Correlation: shared block, OCN, carrier, parent, rate center")
    else:
        console.print("  [yellow]No warehouse — falling back to network sources[/]")
        console.print("  Block scans (RoboKiller sampling per thousands block)")
        console.print("  Carrier mapping (LCG + Telcodata per NPA-NXX)")
    console.print(f"  Output: {output}")
    console.print()

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("Investigating...", total=None)

        report = asyncio.run(
            run_block_investigation(targets, cache, output, warehouse=wh, watchlist=known)
        )

        progress.update(task, completed=True, description="Investigation complete")

    cache.close()
    if wh is not None:
        wh.close()

    _print_investigation_signals(report)

    # Print cross-reference summary
    xref = report.get("cross_references", {})

    if xref.get("shared_lata"):
        table = Table(title="Shared LATA Clusters")
        table.add_column("LATA")
        table.add_column("Numbers")
        for lata, nums in xref["shared_lata"].items():
            table.add_row(lata, ", ".join(nums))
        console.print(table)
        console.print()

    if xref.get("shared_ocn"):
        table = Table(title="Shared OCN (Originating Company Number)")
        table.add_column("OCN")
        table.add_column("Numbers")
        for ocn, nums in xref["shared_ocn"].items():
            table.add_row(ocn, ", ".join(nums))
        console.print(table)
        console.print()

    density = xref.get("block_reputation_density", {})
    if density:
        table = Table(title="Block Reputation Density (sampled)")
        table.add_column("Block", style="cyan")
        table.add_column("Negative Numbers Found", style="red")
        table.add_column("Total Calls", style="yellow")
        table.add_column("Sample Hits")
        for block_key, info in sorted(density.items(), key=lambda x: -x[1]["total_calls_across_block"]):
            table.add_row(
                f"{block_key}XXX",
                str(info["negative_numbers_found"]),
                str(info["total_calls_across_block"]),
                ", ".join(info["numbers"][:5]) + ("..." if len(info["numbers"]) > 5 else ""),
            )
        console.print(table)
        console.print()

    table = Table(title="NPA-NXX Carrier Landscape")
    table.add_column("Prefix", style="cyan")
    table.add_column("Rate Center")
    table.add_column("State")
    table.add_column("LATA")
    table.add_column("Prefix Carrier")
    table.add_column("Telcodata Blocks")
    for cm in report.get("carrier_maps", []):
        telco_summary = "; ".join(
            f"{b.get('block_id','?')}: {b.get('company','?')}"
            for b in cm.get("telcodata_blocks", [])[:5]
        )
        table.add_row(
            cm["npa_nxx"],
            cm.get("rate_center", "-"),
            cm.get("state", "-"),
            cm.get("lata", "-"),
            cm.get("prefix_carrier", "-"),
            telco_summary or "-",
        )
    console.print(table)

    console.print(f"\n[green]Full report written to {output}[/]")


@app.command()
def graph(
    report: Path | None = typer.Option(
        None, "--report", "-r", help="Investigation JSON to export"
    ),
    input_file: Path | None = typer.Option(
        None, "--input", "-i", help="Newline-delimited numbers (correlates first)"
    ),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Output path; extension is set by --format"
    ),
    fmt: str = typer.Option(
        "both", "--format", "-f", help="Export format: graphml, json, or both"
    ),
    no_callbacks: bool = typer.Option(
        False, "--no-callbacks", help="Skip caller-ID/callback edges from complaint data"
    ),
    db_path: Path | None = typer.Option(None, "--db-path", help="DuckDB warehouse path"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Export an investigation as a node/edge graph for external analysis."""
    _setup_logging(verbose)
    cfg = get_config()

    if fmt not in ("graphml", "json", "both"):
        console.print(f"[red]Unknown format: {fmt}. Use graphml, json, or both.[/]")
        raise typer.Exit(1)
    if report is None and input_file is None:
        console.print("[red]Provide --report REPORT.json or --input NUMBERS.txt[/]")
        raise typer.Exit(1)

    if output is None:
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        output = Path(f"graph_{ts}")

    resolved: list[dict] = []
    correlations: dict = {}
    wh = None

    if report is not None:
        if not report.exists():
            console.print(f"[red]Report not found: {report}[/]")
            raise typer.Exit(1)
        with open(report) as f:
            data = json.load(f)
        resolved = data.get("providers") or []
        correlations = data.get("correlations") or {}
        if not resolved:
            console.print(
                "[yellow]That report has no resolved targets — was it produced "
                "without a warehouse?[/]"
            )
            raise typer.Exit(1)
        wh = None if no_callbacks else open_investigation_warehouse()
    else:
        if not input_file.exists():
            console.print(f"[red]Input file not found: {input_file}[/]")
            raise typer.Exit(1)
        wh = Warehouse(Path(db_path or cfg.warehouse.db_path).expanduser(), read_only=True)
        if not wh.has_data("blocks"):
            console.print("[red]Warehouse has no block data — run 'sync' first.[/]")
            raise typer.Exit(1)

        targets = []
        for raw in input_file.read_text().splitlines():
            parsed = parse_phone(raw) if raw.strip() else None
            if parsed is None:
                if raw.strip():
                    console.print(f"[yellow]Skipping invalid: {raw.strip()}[/]")
                continue
            e164, npa, nxx, xxxx = parsed
            targets.append({"e164": e164, "npa": npa, "nxx": nxx, "xxxx": xxxx})

        if not targets:
            console.print("[yellow]No valid phone numbers found.[/]")
            raise typer.Exit(0)

        result = run_warehouse_correlation(wh, targets)
        correlations = result["correlations"]
        resolved = [
            {
                "e164": r["e164"],
                "npa": r["npa"],
                "nxx": r["nxx"],
                "block": r["block"],
                "ocn": r["ocn"],
                "carrier": r["company"],
                "provider_entity": r["legal_name"] or r["business_name"],
                "provider_parent": r["holding_company"],
                "provider_foreign": r["foreign_provider"],
                "provider_country": r["country"],
                "provider_comm_type": r["principal_comm_type"],
                "provider_agent": r["dc_agent"],
                "provider_resolution": r["provider_resolution"],
                "rate_center": r["rate_center"],
                "state": r["state"],
                "block_status": r["status_desc"],
                "block_assigned": r["date_assigned"],
            }
            for r in result["resolved_targets"]
        ]

    console.print("[bold]Building investigation graph[/]")
    console.print(f"  Source:  {report or input_file}")
    console.print(f"  Numbers: {len(resolved)}")
    console.print(f"  Format:  {fmt}")
    console.print()

    built = build_graph(
        resolved,
        correlations=correlations,
        warehouse=wh,
        include_callbacks=not no_callbacks,
    )
    if wh is not None:
        wh.close()

    written = write_graph(built, output, fmt)
    counts = built.counts()

    table = Table(title="Graph Contents")
    table.add_column("Kind", style="cyan")
    table.add_column("Count", justify="right")
    table.add_column("Type", style="dim")
    for kind, count in sorted(counts["nodes"].items(), key=lambda kv: -kv[1]):
        table.add_row(kind, str(count), "node")
    for kind, count in sorted(counts["edges"].items(), key=lambda kv: -kv[1]):
        table.add_row(kind, str(count), "edge")
    console.print(table)

    console.print(
        "\n[dim]Every edge carries its evidence: the dataset it came from and the "
        "field that matched.[/]"
    )
    for path in written:
        console.print(f"[green]Written to {path}[/]")


@app.command()
def deep_scan(
    input_file: Path = typer.Option(..., "--input", "-i", help="Newline-delimited phone numbers"),
    output: Path | None = typer.Option(None, "--output", "-o", help="Output JSON report path"),
    no_neighbors: bool = typer.Option(False, "--no-neighbors", help="Skip adjacent thousands-block scanning"),
    no_twilio: bool = typer.Option(False, "--no-twilio", help="Skip Twilio verification of hits"),
    concurrency: int = typer.Option(5, "--concurrency", "-c", help="Max concurrent requests"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Exhaustive block scan: scan every number in target thousands blocks + neighbors via RoboKiller."""
    _setup_logging(verbose)

    if not input_file.exists():
        console.print(f"[red]Input file not found: {input_file}[/]")
        raise typer.Exit(1)

    raw_numbers = [line.strip() for line in input_file.read_text().splitlines() if line.strip()]
    targets: list[dict] = []
    for raw in raw_numbers:
        # Scanning deliberately probes unassigned ranges, so a number only has
        # to be structurally possible, not currently valid.
        parsed = parse_phone(raw, strict=False)
        if parsed is None:
            console.print(f"[yellow]Skipping unparseable: {raw}[/]")
            continue
        e164, npa, nxx, xxxx = parsed
        targets.append({"e164": e164, "npa": npa, "nxx": nxx, "xxxx": xxxx})

    if not targets:
        console.print("[yellow]No usable phone numbers found.[/]")
        raise typer.Exit(0)

    if output is None:
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        output = Path(f"deep_scan_{ts}.json")

    blocks_per_target = 3 if not no_neighbors else 1
    unique_blocks = len(set(
        (t["npa"], t["nxx"], t["xxxx"][0]) for t in targets
    ))
    est_blocks = unique_blocks * blocks_per_target
    est_numbers = est_blocks * 1000

    cfg = get_config()
    est_time_mins = (est_numbers * cfg.rate_limits.robokiller_interval) / 60

    console.print(f"[bold]Deep scan for {len(targets)} target numbers[/]")
    console.print(f"  Estimated blocks to scan: ~{est_blocks}")
    console.print(f"  Estimated numbers to check: ~{est_numbers}")
    console.print(f"  Estimated time: ~{est_time_mins:.0f} minutes")
    console.print(f"  Neighbor blocks: {'yes' if not no_neighbors else 'no'}")
    console.print(f"  Twilio verification: {'yes' if not no_twilio else 'no'}")
    console.print(f"  Output: {output}")
    console.print()
    console.print(f"[yellow]Rate limiting: {cfg.rate_limits.robokiller_interval}s per RoboKiller request.[/]")
    console.print()

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("Scanning...", total=None)

        def on_progress(msg: str) -> None:
            progress.update(task, description=msg)

        report = asyncio.run(
            run_deep_scan(
                targets,
                output,
                scan_neighbors=not no_neighbors,
                twilio_verify=not no_twilio,
                concurrency=concurrency,
                on_progress=on_progress,
            )
        )

        progress.update(task, completed=True, description="Deep scan complete")

    summary = report.get("summary", {})
    console.print()

    table = Table(title="Block Scan Results")
    table.add_column("Block", style="cyan")
    table.add_column("Negative Hits", style="red")
    table.add_column("Total Calls", style="yellow")
    for bs in report.get("blocks_scanned", []):
        table.add_row(
            f"{bs['block']}XXX",
            str(bs["negative_hits"]),
            str(bs["total_calls"]),
        )
    console.print(table)
    console.print()

    anonyome = report.get("anonyome_hits", [])
    if anonyome:
        table = Table(title=f"Anonyome Labs / MySudo Numbers ({len(anonyome)} found)")
        table.add_column("Number", style="cyan")
        table.add_column("Calls", style="red")
        table.add_column("Reports")
        table.add_column("Carrier")
        table.add_column("Line Type")
        for h in sorted(anonyome, key=lambda x: -(x.get("spam_total_calls") or 0))[:50]:
            table.add_row(
                h["formatted"],
                str(h.get("spam_total_calls") or "-"),
                str(h.get("spam_user_reports") or "-"),
                h.get("current_carrier", "-"),
                h.get("line_type", "-"),
            )
        if len(anonyome) > 50:
            console.print(f"  ... and {len(anonyome) - 50} more (see full report)")
        console.print(table)
        console.print()

    other_voip = report.get("other_voip_hits", [])
    if other_voip:
        table = Table(title=f"Other nonFixedVoip Numbers ({len(other_voip)} found)")
        table.add_column("Number", style="cyan")
        table.add_column("Calls", style="red")
        table.add_column("Carrier")
        for h in sorted(other_voip, key=lambda x: -(x.get("spam_total_calls") or 0))[:20]:
            table.add_row(
                h["formatted"],
                str(h.get("spam_total_calls") or "-"),
                h.get("current_carrier", "-"),
            )
        console.print(table)
        console.print()

    carriers = summary.get("unique_carriers", [])
    if carriers:
        table = Table(title="Unique Carriers Found")
        table.add_column("Carrier")
        table.add_column("Count")
        from collections import Counter
        carrier_counts = Counter(
            h.get("current_carrier", "unknown")
            for h in report.get("all_negative_hits", [])
            if h.get("current_carrier")
        )
        for carrier, count in carrier_counts.most_common():
            table.add_row(carrier, str(count))
        console.print(table)
        console.print()

    console.print("[bold]Summary:[/]")
    console.print(f"  Blocks scanned:        {summary.get('blocks_scanned', 0)}")
    console.print(f"  Numbers checked:       {summary.get('numbers_scanned', 0)}")
    console.print(f"  Total negative hits:   {summary.get('total_negative_hits', 0)}")
    console.print(f"  Anonyome Labs numbers: {summary.get('anonyome_count', 0)}")
    console.print(f"  Other VoIP numbers:    {summary.get('other_voip_count', 0)}")
    console.print(f"\n[green]Full report written to {output}[/]")


@app.command()
def mcp(
    db_path: Path | None = typer.Option(None, "--db-path", help="DuckDB warehouse path"),
    allow_paid: bool = typer.Option(
        False,
        "--allow-paid",
        help="Also offer paid lookups, which send numbers to Telnyx or Twilio and cost money",
    ),
    max_spend: float = typer.Option(
        1.0, "--max-spend", min=0.0, help="Most paid lookups may cost while this server runs, USD"
    ),
    watchlist: Path | None = typer.Option(
        None,
        "--watchlist",
        help="CSV of numbers you already know about. The agent is shown the entries that "
        "match what it asks about, and never the list",
    ),
) -> None:
    """Serve the warehouse to an AI agent over the Model Context Protocol.

    Started by the agent's own application, not by hand; the README shows the
    configuration. The free tools send nothing anywhere. Paid lookups are not
    offered at all without --allow-paid, and never exceed --max-spend.
    """
    try:
        from ratecenter.mcp_server import build_server

        server = build_server(
            db_path=db_path, allow_paid=allow_paid, max_spend=max_spend,
            # Named here or not used. One set in the configuration was put there
            # for this machine, and an agent's model may run on another.
            watchlist=_load_watchlist(watchlist) if watchlist else None,
        )
    except ModuleNotFoundError as exc:
        if (exc.name or "").split(".")[0] != "mcp":
            raise
        console.print("[red]This needs the MCP extra: pip install 'ratecenter\\[mcp]'[/]")
        raise typer.Exit(1) from exc
    server.run("stdio")


@app.command()
def calibrate(
    enriched: Path = typer.Argument(..., help="JSON or JSONL output of `enrich`"),
    labels: Path = typer.Argument(..., help="CSV of number,label for cases whose answer is known"),
    model: str = typer.Option("fraud", "--model", "-m", help="fraud or synthetic"),
    min_support: int = typer.Option(
        10, "--min-support", help="Evaluated cases needed per class before a weight is suggested"
    ),
    output: Path | None = typer.Option(None, "--output", "-o", help="Write the full report as JSON"),
    toml: Path | None = typer.Option(
        None, "--toml", help="Write the suggested weights as a config.toml section"
    ),
) -> None:
    """Measure the scoring weights against cases whose answer you already know.

    Reports, per signal, how often it fired on your positives and negatives,
    how often it could not be evaluated, and the weight that evidence would
    support. Nothing is changed: the suggestion is written out for you to
    review and paste into config.toml.
    """
    from ratecenter.calibration import (
        CalibrationError,
        load_labels,
        load_records,
    )
    from ratecenter.calibration import (
        calibrate as run_calibration,
    )

    try:
        report = run_calibration(
            load_records(enriched), load_labels(labels), model=model, min_support=min_support
        )
    except (CalibrationError, OSError) as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc

    console.print(
        f"[bold]{model}[/]: {report.positives} positive, {report.negatives} negative"
        f" ({report.unmeasured_records} labelled but unmeasured, "
        f"{report.unlabelled} record(s) without a label, "
        f"{report.unmatched_labels} label(s) without a record)\n"
    )

    def pct(fired: int, evaluated: int) -> str:
        return f"{fired}/{evaluated} ({fired / evaluated:.0%})" if evaluated else "-"

    table = Table(title="Signals, strongest evidence first")
    table.add_column("Signal", style="cyan")
    table.add_column("Fired on positives", justify="right")
    table.add_column("Fired on negatives", justify="right")
    table.add_column("Unmeasured", justify="right")
    table.add_column("Weight", justify="right")
    table.add_column("Suggested", justify="right")
    table.add_column("Note", style="dim")
    for s in report.signals:
        suggested = "kept" if s.suggested_weight is None else f"{s.suggested_weight:g}"
        table.add_row(
            s.signal,
            pct(s.fired_pos, s.evaluated_pos),
            pct(s.fired_neg, s.evaluated_neg),
            str(s.missing),
            f"{s.current_weight:g}",
            suggested,
            s.note,
        )
    console.print(table)

    bands = report.bands_current
    console.print("\n[bold]Current bands[/] (low / medium / high)")
    for kind in ("positive", "negative"):
        b = bands[kind]
        console.print(f"  {kind:9} {b['low']:>5} / {b['medium']:>5} / {b['high']:>5}")
    console.print(
        f"\nAUC with current weights:   {report.auc_current:.3f}\n"
        f"AUC with suggested weights: {report.auc_suggested:.3f}  "
        "[dim](measured on the same cases it was derived from: an upper bound)[/]"
    )
    for warning in report.warnings:
        console.print(f"[yellow]Warning: {warning}[/]")
    console.print(
        "\n[dim]Signals are weighed one at a time, as if independent. Hold cases "
        "back and score them with the suggested weights before adopting them.[/]"
    )

    if output:
        output.write_text(json.dumps(report.as_dict(), indent=2))
        console.print(f"\nReport written to {output}")
    if toml:
        toml.write_text(report.as_toml())
        console.print(f"Suggested weights written to {toml}")


@app.command()
def verify_sample(
    report: Path | None = typer.Option(
        None, "--report", "-r", help="Investigation JSON (or enrich JSONL) to select from"
    ),
    bands: list[str] | None = typer.Option(
        None, "--band", "-b", help="Score band to verify: high, medium, low (repeatable)"
    ),
    include_unmeasured: bool = typer.Option(
        False, "--include-unmeasured", help="Also verify numbers whose scores had no inputs"
    ),
    no_telnyx: bool = typer.Option(False, "--no-telnyx", help="Skip the Telnyx LRN dip"),
    no_twilio: bool = typer.Option(False, "--no-twilio", help="Skip the Twilio lookup"),
    max_cost: float | None = typer.Option(
        None, "--max-cost", help="Refuse to run if the projection exceeds this many USD"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the cost confirmation prompt"),
    scan_file: Path | None = typer.Option(
        None, "--scan", "-s", help="Deep scan JSON — legacy stratified sampling path"
    ),
    per_block: int | None = typer.Option(
        None, "--per-block", "-n", help="Legacy: lookups per thousands block (needs --scan)"
    ),
    output: Path | None = typer.Option(None, "--output", "-o", help="Output JSON report path"),
    concurrency: int = typer.Option(5, "--concurrency", "-c", help="Max concurrent requests"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose logging"),
) -> None:
    """Verify the numbers the local joins flagged, with the cost shown up front."""
    _setup_logging(verbose)
    cfg = get_config()

    if output is None:
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        output = Path(f"verification_{ts}.json")

    # --- legacy path: stratified sample from a deep scan ---
    if scan_file is not None or per_block is not None:
        if scan_file is None:
            console.print("[red]--per-block is the legacy path and needs --scan[/]")
            raise typer.Exit(1)
        _run_legacy_sample(scan_file, output, per_block or 25, cfg)
        return

    if report is None:
        console.print(
            "[red]Provide --report REPORT.json (from `investigate`), or --scan for the "
            "legacy sampling path[/]"
        )
        raise typer.Exit(1)
    if not report.exists():
        console.print(f"[red]Report not found: {report}[/]")
        raise typer.Exit(1)

    candidates = load_candidates(report)
    if not candidates:
        console.print("[yellow]No scored numbers in that report.[/]")
        raise typer.Exit(0)

    selected_bands = [b.strip().lower() for b in (bands or ["high"]) for b in b.split(",")]
    targets = select_by_band(
        candidates, bands=selected_bands, include_unmeasured=include_unmeasured
    )

    console.print("[bold]Selective verification[/]")
    console.print(f"  Source:   {report}")
    console.print(f"  Scored:   {len(candidates)} numbers")
    console.print(f"  Bands:    {', '.join(selected_bands)}")
    console.print(f"  Selected: {len(targets)} numbers")
    console.print()

    if not targets:
        console.print(
            "[yellow]Nothing in those bands — nothing to verify and nothing spent.[/]"
        )
        raise typer.Exit(0)

    use_telnyx = not no_telnyx and cfg.sources.telnyx.is_available()
    use_twilio = not no_twilio and cfg.sources.twilio.is_available()
    if not use_telnyx and not use_twilio:
        console.print(
            "[red]No paid source is configured and enabled — set TELNYX_API_KEY or "
            "Twilio credentials.[/]"
        )
        raise typer.Exit(1)

    plan = project_cost(len(targets), use_telnyx=use_telnyx, use_twilio=use_twilio)

    table = Table(title="Projected Cost")
    table.add_column("Source", style="cyan")
    table.add_column("Per lookup", justify="right")
    table.add_column("Numbers", justify="right")
    table.add_column("Subtotal", justify="right")
    table.add_column("Packages", style="dim")
    for item in plan["items"]:
        table.add_row(
            item["source"],
            f"${item['per_lookup']:.4f}",
            str(item["count"]),
            f"${item['subtotal']:.2f}",
            ", ".join(item.get("packages", [])) or "LRN only",
        )
    console.print(table)
    console.print(f"[bold]Projected total: ${plan['total_usd']:.2f}[/]")
    if plan["unpriced_packages"]:
        console.print(
            f"  [yellow]Not included — no published rate: "
            f"{', '.join(plan['unpriced_packages'])}[/]"
        )
    console.print()

    if max_cost is not None and plan["total_usd"] > max_cost:
        console.print(
            f"[red]Projection ${plan['total_usd']:.2f} exceeds --max-cost "
            f"${max_cost:.2f}; nothing spent.[/]"
        )
        raise typer.Exit(1)

    if not yes and not typer.confirm(f"Spend ~${plan['total_usd']:.2f} verifying "
                                     f"{len(targets)} numbers?"):
        console.print("[yellow]Cancelled — nothing spent.[/]")
        raise typer.Exit(0)

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("Verifying...", total=None)

        def on_progress(msg: str) -> None:
            progress.update(task, description=msg)

        results = asyncio.run(
            verify_targets(
                targets,
                use_telnyx=use_telnyx,
                use_twilio=use_twilio,
                concurrency=concurrency,
                on_progress=on_progress,
            )
        )
        progress.update(task, completed=True, description="Verification complete")

    summary = summarize(results, plan, report)
    with open(output, "w") as f:
        json.dump(summary, f, indent=2, default=str)

    console.print()
    table = Table(title="Verification Results")
    table.add_column("Number", style="cyan")
    table.add_column("Selected because", style="dim")
    table.add_column("Carrier")
    table.add_column("Line type")
    table.add_column("Ported")
    table.add_column("Status")
    for record in results[:50]:
        table.add_row(
            str(record.get("e164", "-")),
            str(record.get("selected_because", ""))[:34],
            (record.get("current_carrier") or record.get("current_spid_carrier") or "-")[:22],
            record.get("line_type") or "-",
            {True: "yes", False: "no"}.get(record.get("ported"), "-"),
            record.get("verify_detail", "-"),
        )
    console.print(table)

    stats = summary["results"]
    console.print()
    console.print(f"  Verified:  {stats['verified']}/{stats['selected']}")
    console.print(f"  Ported:    {stats['ported_count']}")
    console.print(
        f"  Actual spend: [bold]${summary['actual_cost_usd']:.2f}[/] "
        f"(projected ${plan['total_usd']:.2f})"
    )
    console.print(f"\n[green]Full report written to {output}[/]")


def _run_legacy_sample(scan_file: Path, output: Path, per_block: int, cfg) -> None:
    """The original stratified-sample path, kept as a fallback."""
    if not scan_file.exists():
        console.print(f"[red]Scan file not found: {scan_file}[/]")
        raise typer.Exit(1)

    with open(scan_file) as f:
        scan = json.load(f)
    n_blocks = len(scan.get("blocks_scanned", []))
    total_lookups = n_blocks * per_block
    est_cost = total_lookups * cfg.sources.twilio.cost_for()

    console.print("[bold]Twilio Stratified Sample Verification (legacy path)[/]")
    console.print(f"  Scan source: {scan_file}")
    console.print(f"  Blocks: {n_blocks}")
    console.print(f"  Sample size: {per_block} per block = {total_lookups} total lookups")
    console.print(f"  Estimated cost: [yellow]${est_cost:.2f}[/]")
    console.print(f"  Output: {output}")
    console.print(
        "  [dim]Prefer --report: it verifies what the local joins flagged rather "
        "than sampling everything scanned.[/]"
    )
    console.print()

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("Verifying...", total=None)
        report = asyncio.run(twilio_sample_from_scan(scan_file, output, per_block=per_block))
        progress.update(task, completed=True, description="Verification complete")

    results = report.get("results", {})
    console.print()
    console.print("[bold]Overall Results:[/]")
    console.print(f"  Verified:          {results.get('total_verified', 0)}")
    console.print(f"  nonFixedVoip:      {results.get('non_fixed_voip_count', 0)}")
    console.print(f"  Unique carriers:   {len(results.get('unique_carriers', []))}")
    console.print(f"\n[green]Full report written to {output}[/]")


if __name__ == "__main__":
    app()
