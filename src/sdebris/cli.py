"""``sdebris`` command-line interface.

Examples
--------
    sdebris fetch --group iridium-33-debris
    sdebris screen --norad 25544 --window-hours 72 --threshold-km 25
    sdebris screen --norad 25544 --no-fetch --alert
    sdebris catalog
"""

from __future__ import annotations

import os
from datetime import datetime

import click
from rich.console import Console
from rich.table import Table

from sdebris import __version__
from sdebris.alerts import AlertDispatcher
from sdebris.config import Config, load_config, load_env
from sdebris.ingest import TLECache, refresh_catalog
from sdebris.ontology import Database, persist_screening_result
from sdebris.reports import write_report
from sdebris.screening.screen import ScreeningResult, screen_target

console = Console()

_TIER_STYLE = {"critical": "bold red", "watch": "yellow", "nominal": "green"}


def _database_url(override: str | None, config: Config) -> str:
    """Resolve which database the CLI should write to.

    An explicit flag wins, then the environment, then the config file. The
    environment has to be consulted here rather than left to
    ``resolve_database_url``: passing the config value straight through
    shadowed ``SDEBRIS_DATABASE_URL`` entirely, so the CLI wrote to the local
    SQLite file while the API was pointed at Postgres, and a `screen --persist-
    ontology` appeared to succeed while putting its events somewhere nobody
    was reading.
    """
    return override or os.getenv("SDEBRIS_DATABASE_URL") or config.ontology.database_url


@click.group(help="Space debris SSA tool — conjunction screening from public TLE data.")
@click.version_option(__version__, prog_name="sdebris")
def cli() -> None:
    # So the CLI and the API read the same database and credentials.
    load_env()


@cli.command(help="Refresh the local TLE cache from CelesTrak.")
@click.option("--group", default=None, help="CelesTrak group (default: from config).")
@click.option("--config", "config_path", type=click.Path(exists=True), default=None)
def fetch(group: str | None, config_path: str | None) -> None:
    config = load_config(config_path)
    cache = refresh_catalog(config, group=group)
    group_name = group or config.ingestion.default_group
    stale = cache.stale_ids(config.ingestion.stale_after_days)
    console.print(
        f"Cache at [cyan]{cache.path}[/cyan]: [bold]{cache.count()}[/bold] objects "
        f"(group '{group_name}'), [yellow]{len(stale)}[/yellow] stale."
    )
    cache.close()


@cli.command(help="Show local TLE cache statistics.")
@click.option("--config", "config_path", type=click.Path(exists=True), default=None)
def catalog(config_path: str | None) -> None:
    config = load_config(config_path)
    cache = TLECache(config.resolve_path(config.ingestion.cache_path))
    stale = set(cache.stale_ids(config.ingestion.stale_after_days))
    console.print(f"[bold]{cache.count()}[/bold] objects cached ([yellow]{len(stale)} stale[/yellow]).")
    cache.close()


@cli.command("ontology-init", help="Initialize the local operational ontology database.")
@click.option("--database-url", default=None, help="Override the configured database URL.")
@click.option("--config", "config_path", type=click.Path(exists=True), default=None)
def ontology_init(database_url: str | None, config_path: str | None) -> None:
    config = load_config(config_path)
    database = Database(_database_url(database_url, config))
    database.initialize()
    console.print(f"Ontology database initialized at [cyan]{database.engine.url}[/cyan]")
    database.engine.dispose()


@cli.command(
    "refresh-watched",
    help="Save current element sets for every actively watched object.",
)
@click.option("--database-url", default=None, help="Override the configured database URL.")
@click.option("--config", "config_path", type=click.Path(exists=True), default=None)
def refresh_watched(database_url: str | None, config_path: str | None) -> None:
    from sdebris.monitoring import refresh_watched_element_sets

    config = load_config(config_path)
    database = Database(_database_url(database_url, config))
    database.initialize()
    with database.session_factory() as session:
        summary = refresh_watched_element_sets(session)
    database.engine.dispose()
    console.print(
        f"Watched objects: {summary['watched']} · "
        f"[green]{len(summary['refreshed'])}[/green] refreshed · "
        f"{len(summary['up_to_date'])} already current · "
        f"[red]{len(summary['failed'])}[/red] failed"
    )
    for norad_id, reason in sorted(summary["failed"].items()):
        console.print(f"  NORAD {norad_id}: {reason}")
    if summary["skipped_over_limit"]:
        console.print(f"  {len(summary['skipped_over_limit'])} over the per-run limit, skipped")
    if summary["failed"] and not summary["refreshed"]:
        raise click.ClickException("no watched object could be refreshed")


@cli.command(help="Screen the catalog against a target NORAD id.")
@click.option("--norad", required=True, help="Target NORAD catalog id (e.g. 25544).")
@click.option("--group", default=None, help="CelesTrak group to screen against.")
@click.option("--config", "config_path", type=click.Path(exists=True), default=None)
@click.option("--window-hours", type=float, default=None, help="Override propagation window.")
@click.option("--step-sec", type=int, default=None, help="Override propagation step (s).")
@click.option("--threshold-km", type=float, default=None, help="Override report threshold (km).")
@click.option("--start", default=None, help="ISO-8601 UTC start time (default: now).")
@click.option("--no-fetch", is_flag=True, help="Use the cache only; do not hit CelesTrak.")
@click.option("--alert", is_flag=True, help="Dispatch alerts for critical events.")
@click.option("--no-report", is_flag=True, help="Skip writing CSV/JSON report files.")
@click.option(
    "--persist-ontology",
    is_flag=True,
    help="Version inputs and persist events, assessments, cases, audit, and lineage.",
)
def screen(
    norad: str, group: str | None, config_path: str | None,
    window_hours: float | None, step_sec: int | None, threshold_km: float | None,
    start: str | None, no_fetch: bool, alert: bool, no_report: bool,
    persist_ontology: bool,
) -> None:
    config = load_config(config_path)
    if window_hours is not None:
        config.propagation.window_hours = window_hours
    if step_sec is not None:
        config.propagation.step_sec = step_sec
    if threshold_km is not None:
        config.screening.report_threshold_km = threshold_km

    # Acquire data.
    if no_fetch:
        cache = TLECache(config.resolve_path(config.ingestion.cache_path))
    else:
        with console.status("Refreshing TLE catalog from CelesTrak..."):
            cache = refresh_catalog(config, group=group, extra_norad_ids=[norad])

    target = cache.get(norad)
    if target is None:
        cache.close()
        raise click.ClickException(
            f"Target NORAD {norad} not found in cache. Run `sdebris fetch` or drop --no-fetch."
        )
    objects = cache.all()
    data = _data_freshness(cache, objects)
    cache.close()
    if not data["live"]:
        # Results built on stale or bundled sample data must not look live.
        note = (
            "CelesTrak could not be reached for "
            + (", ".join(data["failed"]) or "part of the catalogue")
            + ("; bundled 2024 SAMPLE data is in use" if data["used_sample"] else "; cached data is in use")
        )
        console.print(f"[bold yellow]Warning:[/bold yellow] {note}")
        if os.getenv("GITHUB_ACTIONS"):
            print(f"::warning::{note}")
        if data["used_sample"] and (persist_ontology or alert):
            # The sample is from 2024. Saved, it became the newest run of the
            # group: the public picture and the API's CelesTrak fallback then
            # screened against it as though it were current.
            raise click.ClickException(
                "refusing to save or alert on bundled sample data; "
                "nothing was written. Retry when CelesTrak is reachable."
            )

    start_dt = datetime.fromisoformat(start) if start else None
    with console.status(f"Screening {len(objects)} objects against {target.name}..."):
        result = screen_target(target, objects, config, start=start_dt)

    _print_summary(result)

    if not no_report:
        paths = write_report(result, config)
        console.print(f"\nReport: [cyan]{paths.csv}[/cyan]\nMetadata: [cyan]{paths.json}[/cyan]")

    if alert:
        dispatched = AlertDispatcher(config).dispatch(result)
        console.print(f"Alerts dispatched for [bold]{len(dispatched)}[/bold] critical event(s).")

    if persist_ontology:
        database = Database(_database_url(None, config))
        database.initialize()
        with (
            console.status("Versioning inputs and persisting the ontology run..."),
            database.session_factory() as session,
        ):
            summary = persist_screening_result(session, result, objects, config, group=group)
        database.engine.dispose()
        console.print(
            f"Ontology run: [cyan]{summary.screening_run_id}[/cyan] · "
            f"{summary.objects_versioned} versioned objects · "
            f"{summary.events_created} events · {summary.cases_opened} cases opened"
        )


def _data_freshness(cache: TLECache, objects: list) -> dict[str, object]:
    """Whether a screening's inputs were live, cached or bundled sample data."""
    report = cache.refresh_report
    summary = report.as_dict() if report else {
        "fetched": [], "fresh": [], "failed": [], "used_sample": False, "live": True
    }
    if "sample" in cache.sources([obj.norad_id for obj in objects]):
        summary["used_sample"] = True
        summary["live"] = False
    return summary


def _print_summary(result: ScreeningResult) -> None:
    meta = result.metadata()
    by_tier = meta["events_by_tier"]
    console.print(
        f"\n[bold]{result.target_name}[/bold] (NORAD {result.target_norad}) — "
        f"screened {result.n_screened} objects over {result.window_hours:g} h\n"
        f"Events: [bold red]{by_tier['critical']} critical[/bold red], "
        f"[yellow]{by_tier['watch']} watch[/yellow], "
        f"[green]{by_tier['nominal']} nominal[/green]  "
        f"([yellow]{result.n_stale} stale TLEs[/yellow])"
    )
    if not result.events:
        console.print("[dim]No close approaches within the report threshold.[/dim]")
        return

    table = Table(show_header=True, header_style="bold")
    for col in ["Tier", "Secondary", "NORAD", "TCA (UTC)", "Miss (km)", "Rel v (km/s)", "Pc"]:
        table.add_column(col)
    df = result.to_dataframe()
    for _, row in df.head(20).iterrows():
        tier = str(row["risk_tier"])
        table.add_row(
            f"[{_TIER_STYLE.get(tier, '')}]{tier}[/]",
            str(row["secondary_name"])[:24],
            str(row["secondary_norad"]),
            str(row["tca_utc"])[:19],
            f"{row['miss_distance_km']:.3f}",
            f"{row['relative_speed_km_s']:.3f}",
            f"{row['probability_of_collision']:.2e}",
        )
    console.print(table)
    if len(df) > 20:
        console.print(f"[dim]... {len(df) - 20} more in the report CSV.[/dim]")


if __name__ == "__main__":
    cli()
