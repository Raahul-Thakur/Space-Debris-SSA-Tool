"""Screening from saved element sets when CelesTrak cannot be reached.

The hosted API's outbound addresses are shared, and CelesTrak throttles them
at times: every screening then failed with "not available in the catalog",
because the bundled sample file is not in the image either. The scheduled
screening saves what it screens, so the API falls back to that copy.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from sdebris.config import load_config
from sdebris.ingest.cache import TLECache
from sdebris.ingest.celestrak import RefreshReport
from sdebris.jobs import manager as manager_module
from sdebris.jobs.manager import ScreeningJobManager
from sdebris.models import SpaceObject
from sdebris.ontology import Database, persist_screening_result
from sdebris.ontology.catalog_fallback import group_from_database, object_from_database
from sdebris.ontology.orm import ScreeningJobRecord, ScreeningRunRecord
from sdebris.ontology.schemas import ScreeningJobCreate
from sdebris.screening.screen import ScreeningResult

ISS = SpaceObject(
    "25544",
    "ISS (ZARYA)",
    "1 25544U 98067A   24001.00000000  .00016717  00000+0  10270-3 0  9003",
    "2 25544  51.6421  10.3493 0006703  88.3949  31.2568 15.50015354  9008",
)
DEBRIS = SpaceObject(
    "33772",
    "IRIDIUM 33 DEB",
    "1 33772U 97051C   24001.00000000  .00001234  00000+0  30000-3 0  9001",
    "2 33772  86.3950 120.4500 0010000  90.0000 270.0000 14.34000000  9000",
)


def _database(tmp_path) -> Database:
    database = Database(f"sqlite:///{(tmp_path / 'ontology.db').as_posix()}")
    database.initialize()
    return database


def _save_run(
    database: Database,
    catalog: list[SpaceObject],
    group: str | None,
    ran_at: datetime | None = None,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    result = ScreeningResult(
        target_norad=catalog[0].norad_id,
        target_name=catalog[0].name,
        generated_at=now,
        window_start=now,
        window_hours=24,
        step_sec=60,
        report_threshold_km=25,
        n_screened=len(catalog),
        n_stale=0,
        events=[],
    )
    with database.session_factory() as session:
        summary = persist_screening_result(session, result, catalog, load_config(), group=group)
        # The fixtures' elements are from January 2024; date the run with
        # them, as a real run is dated within days of what it fetched.
        run = session.get(ScreeningRunRecord, summary.screening_run_id)
        run.started_at = ran_at or datetime(2024, 1, 2, tzinfo=timezone.utc)
        session.commit()


def test_a_saved_run_records_its_group_and_can_be_read_back(tmp_path) -> None:
    database = _database(tmp_path)
    _save_run(database, [ISS, DEBRIS], group="iridium-33-debris")
    with database.session_factory() as session:
        objects, saved_at = group_from_database(session, "iridium-33-debris", "iridium-33-debris")
        other, _ = group_from_database(session, "cosmos-2251-debris", "iridium-33-debris")
    assert [o.norad_id for o in objects] == ["25544", "33772"]
    assert objects[0].line1 == ISS.line1
    assert saved_at is not None and saved_at.tzinfo is not None
    assert other == []
    database.engine.dispose()


def test_runs_saved_before_the_group_was_recorded_count_as_the_default(tmp_path) -> None:
    database = _database(tmp_path)
    _save_run(database, [ISS, DEBRIS], group=None)
    with database.session_factory() as session:
        run = session.query(ScreeningRunRecord).one()
        run.configuration = {k: v for k, v in run.configuration.items() if k != "catalog_group"}
        session.commit()
        objects, _ = group_from_database(session, "iridium-33-debris", "iridium-33-debris")
    assert {o.norad_id for o in objects} == {"25544", "33772"}
    database.engine.dispose()


def test_the_newest_element_set_of_an_object_wins(tmp_path) -> None:
    database = _database(tmp_path)
    newer = SpaceObject(ISS.norad_id, ISS.name, ISS.line1.replace("24001.", "24010."), ISS.line2)
    _save_run(database, [newer], group="stations")
    _save_run(database, [ISS], group="stations")
    with database.session_factory() as session:
        found = object_from_database(session, "25544")
        missing = object_from_database(session, "00001")
    assert found is not None and found.line1 == newer.line1
    assert missing is None
    database.engine.dispose()


def test_a_screening_runs_from_the_database_when_celestrak_fails(tmp_path, monkeypatch) -> None:
    database = _database(tmp_path)
    _save_run(database, [ISS, DEBRIS], group="iridium-33-debris")

    def unreachable(config, group=None, extra_norad_ids=None, offline_ok=True):
        cache = TLECache(tmp_path / "empty-cache.sqlite")
        cache.refresh_report = RefreshReport(failed=[group, "catnr:25544"])
        return cache

    monkeypatch.setattr(manager_module, "refresh_catalog", unreachable)
    manager = ScreeningJobManager(database.session_factory, enable_executor=False)
    manager.backend = "thread"
    manager.executor = SimpleNamespace(submit=lambda fn, *args: fn(*args))

    job = manager.create(
        ScreeningJobCreate(
            norad_id="25544",
            group="iridium-33-debris",
            window_hours=1,
            step_sec=60,
            threshold_km=25,
            persist_ontology=False,
        )
    )
    with database.session_factory() as session:
        record = session.get(ScreeningJobRecord, job.id)
        assert record.error_message is None, record.error_message
        assert record.status == "succeeded"
        freshness = record.result_payload["data_freshness"]
    assert freshness["live"] is False
    assert freshness["database"]["group"] == "iridium-33-debris"
    assert freshness["database"]["target_epoch"].startswith("2024-01-01")
    database.engine.dispose()


def test_a_run_built_on_old_data_is_skipped(tmp_path) -> None:
    # When CelesTrak was down the scheduled job once saved a run on the
    # bundled 2024 sample; it must not be served as the current group, even
    # though it is the newest run.
    database = _database(tmp_path)
    _save_run(database, [ISS, DEBRIS], group="iridium-33-debris")
    _save_run(
        database,
        [ISS],
        group="iridium-33-debris",
        ran_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )
    with database.session_factory() as session:
        objects, _ = group_from_database(session, "iridium-33-debris", "iridium-33-debris")
    assert [o.norad_id for o in objects] == ["25544", "33772"]
    database.engine.dispose()


def test_only_old_data_means_no_group(tmp_path) -> None:
    database = _database(tmp_path)
    _save_run(
        database, [ISS], group="stations", ran_at=datetime(2026, 11, 30, tzinfo=timezone.utc)
    )
    with database.session_factory() as session:
        objects, saved_at = group_from_database(session, "stations", "iridium-33-debris")
    assert objects == [] and saved_at is None
    database.engine.dispose()
