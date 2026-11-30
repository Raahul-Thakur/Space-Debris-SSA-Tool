"""Watched objects get current element sets from the scheduled run.

Screenings fall back to saved element sets when the hosted API cannot reach
CelesTrak. A watched object's copy used to be only as new as the day it was
added (the ISS's was seven weeks old), because nothing refreshed it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sdebris.models import SpaceObject
from sdebris.monitoring import refresh_watched_element_sets
from sdebris.ontology import Database
from sdebris.ontology.catalog_fallback import object_from_database
from sdebris.ontology.orm import MonitoredObjectRecord
from sdebris.ontology.schemas import ElementSetCreate, SpaceObjectCreate
from sdebris.ontology.service import OntologyService

OLD_L1 = "1 25544U 98067A   24001.00000000  .00016717  00000+0  10270-3 0  9003"
L2 = "2 25544  51.6421  10.3493 0006703  88.3949  31.2568 15.50015354  9008"


def _tle(norad: str, day: str) -> tuple[str, str]:
    return (
        OLD_L1.replace("25544", norad).replace("24001.", f"{day}."),
        L2.replace("25544", norad),
    )


#: Well after the fixtures were saved, so none of them counts as current.
LATER = datetime.now(timezone.utc) + timedelta(days=1)


def _refresh(session, client, **kwargs):
    kwargs.setdefault("now", LATER)
    return refresh_watched_element_sets(session, client, pause_sec=0, **kwargs)


class FakeCelesTrak:
    def __init__(self, failing: set[str] = frozenset()) -> None:
        self.asked: list[str] = []
        self.failing = failing

    def fetch_catnr(self, norad_id: str) -> list[SpaceObject]:
        self.asked.append(norad_id)
        if norad_id in self.failing:
            raise ValueError("timed out")
        line1, line2 = _tle(norad_id, "26330")
        return [SpaceObject(norad_id, f"OBJ {norad_id}", line1, line2)]


def _database(tmp_path) -> Database:
    database = Database(f"sqlite:///{(tmp_path / 'ontology.db').as_posix()}")
    database.initialize()
    with database.session_factory() as session:
        service = OntologyService(session)
        for norad, watcher, active in [
            ("25544", None, True),  # the platform's list
            ("48274", "user-a", True),  # an account's own list
            ("39084", None, False),  # no longer watched
            ("20580", "user-b", True),
        ]:
            record = service.create_space_object(
                SpaceObjectCreate(norad_id=norad, name=f"OBJ {norad}", status="active")
            )
            line1, line2 = _tle(norad, "26280")
            service.add_element_set(
                norad,
                ElementSetCreate(line1=line1, line2=line2, source="seed", parser_version="t"),
            )
            session.add(
                MonitoredObjectRecord(
                    space_object_id=record.id, added_by=watcher, active=active
                )
            )
        session.commit()
    return database


def test_every_actively_watched_object_is_refreshed(tmp_path) -> None:
    database = _database(tmp_path)
    client = FakeCelesTrak()
    with database.session_factory() as session:
        summary = _refresh(session, client)
        iss = object_from_database(session, "25544")
        dropped = object_from_database(session, "39084")
    assert sorted(client.asked) == ["20580", "25544", "48274"]
    assert summary["refreshed"] == ["20580", "25544", "48274"]
    assert iss is not None and iss.epoch.strftime("%Y-%j") == "2026-330"
    assert dropped is not None and dropped.epoch.strftime("%Y-%j") == "2026-280"
    database.engine.dispose()


def test_one_object_failing_does_not_stop_the_others(tmp_path) -> None:
    database = _database(tmp_path)
    with database.session_factory() as session:
        summary = _refresh(session, FakeCelesTrak(failing={"48274"}))
    assert summary["refreshed"] == ["20580", "25544"]
    assert list(summary["failed"]) == ["48274"]
    database.engine.dispose()


def test_the_number_asked_for_in_one_run_is_capped(tmp_path) -> None:
    database = _database(tmp_path)
    client = FakeCelesTrak()
    with database.session_factory() as session:
        summary = _refresh(session, client, limit=2)
    assert len(client.asked) == 2
    assert summary["watched"] == 3
    assert summary["skipped_over_limit"] == ["48274"]
    database.engine.dispose()


def test_objects_saved_recently_are_not_asked_for_again(tmp_path) -> None:
    # CelesTrak blocks clients that re-download unchanged data; everything in
    # the fixture was saved moments ago.
    database = _database(tmp_path)
    client = FakeCelesTrak()
    with database.session_factory() as session:
        summary = _refresh(session, client, now=datetime.now(timezone.utc))
    assert client.asked == []
    assert summary["up_to_date"] == ["20580", "25544", "48274"]
    database.engine.dispose()
