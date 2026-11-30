from click.testing import CliRunner

from sdebris.cli import cli


def test_cli_version() -> None:
    result = CliRunner().invoke(cli, ["--version"])
    assert result.exit_code == 0
    assert "sdebris" in result.output


def test_cli_screen_offline_smoke(tmp_path) -> None:
    # --no-fetch with an empty cache seeded from the sample file path is exercised
    # in integration; here we just confirm the command wiring + error handling.
    result = CliRunner().invoke(cli, ["screen", "--norad", "00000", "--no-fetch"])
    # Either the cache is empty (target not found) or it screens; both are non-crash.
    assert result.exit_code in (0, 1)


def test_cli_initializes_ontology_database(tmp_path) -> None:
    database_url = f"sqlite:///{(tmp_path / 'ontology.db').as_posix()}"
    result = CliRunner().invoke(
        cli, ["ontology-init", "--database-url", database_url]
    )
    assert result.exit_code == 0
    assert (tmp_path / "ontology.db").exists()


def test_screen_refuses_to_save_bundled_sample_data(tmp_path, monkeypatch) -> None:
    # With CelesTrak down the scheduled job once saved a run on the 2024
    # sample, and the site then screened against it as if it were current.
    from sdebris.ingest.cache import TLECache
    from sdebris.ingest.celestrak import RefreshReport
    from sdebris.models import parse_tle_text
    from sdebris.ontology import Database
    from sdebris.ontology.orm import ScreeningRunRecord

    sample = parse_tle_text(
        "ISS (ZARYA)\n"
        "1 25544U 98067A   24001.00000000  .00016717  00000+0  10270-3 0  9003\n"
        "2 25544  51.6421  10.3493 0006703  88.3949  31.2568 15.50015354  9008\n"
    )

    def unreachable(config, group=None, extra_norad_ids=None, offline_ok=True):
        cache = TLECache(tmp_path / "cache.sqlite")
        cache.upsert(sample, source="sample")
        cache.refresh_report = RefreshReport(failed=["iridium-33-debris"], used_sample=True)
        return cache

    monkeypatch.setattr("sdebris.cli.refresh_catalog", unreachable)
    database_url = f"sqlite:///{(tmp_path / 'ontology.db').as_posix()}"
    monkeypatch.setenv("SDEBRIS_DATABASE_URL", database_url)
    result = CliRunner().invoke(
        cli, ["screen", "--norad", "25544", "--no-report", "--persist-ontology"]
    )
    assert result.exit_code != 0
    assert "sample" in result.output
    database = Database(database_url)
    database.initialize()
    with database.session_factory() as session:
        assert session.query(ScreeningRunRecord).count() == 0
    database.engine.dispose()
