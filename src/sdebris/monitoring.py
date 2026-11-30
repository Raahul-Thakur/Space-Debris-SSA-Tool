"""Curated monitoring catalogs and repeatable ontology seeding."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from time import sleep
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sdebris.config import load_config
from sdebris.ingest.celestrak import CelesTrakClient
from sdebris.models import SpaceObject
from sdebris.ontology.orm import ElementSetRecord, MonitoredObjectRecord, SpaceObjectRecord
from sdebris.ontology.schemas import ElementSetCreate, SpaceObjectCreate
from sdebris.ontology.service import OntologyService

# Twenty recognizable objects with standard GP elements available from CelesTrak.
# Hubble (20580) is intentionally not included because it is already part of the
# starter monitored set in the current project database.
WELL_KNOWN_NORAD_IDS = (
    "25544",  # ISS (ZARYA)
    "48274",  # CSS (TIANHE)
    "39084",  # LANDSAT 8
    "49260",  # LANDSAT 9
    "25994",  # TERRA
    "27424",  # AQUA
    "39634",  # SENTINEL-1A
    "40697",  # SENTINEL-2A
    "42063",  # SENTINEL-2B
    "41335",  # SENTINEL-3A
    "43437",  # SENTINEL-3B
    "41866",  # GOES 16
    "43226",  # GOES 17
    "51850",  # GOES 18
    "25338",  # NOAA 15
    "28654",  # NOAA 18
    "33591",  # NOAA 19
    "43013",  # NOAA 20 (JPSS-1)
    "27386",  # ENVISAT
    "00005",  # VANGUARD 1
)


def seed_well_known_objects(
    session: Session, actor: str, *, max_workers: int = 5
) -> dict[str, Any]:
    """Fetch and monitor the curated catalog as one governed database update."""
    config = load_config()
    client = CelesTrakClient(base_url=config.ingestion.base_url)

    def fetch(norad_id: str) -> tuple[str, SpaceObject]:
        objects = client.fetch_catnr(norad_id)
        if not objects:
            raise ValueError(f"NORAD {norad_id} returned no GP elements")
        return norad_id, objects[0]

    fetched: dict[str, SpaceObject] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(fetch, norad_id): norad_id
            for norad_id in WELL_KNOWN_NORAD_IDS
        }
        for future in as_completed(futures):
            norad_id = futures[future]
            try:
                _, fetched[norad_id] = future.result()
            except Exception as exc:  # noqa: BLE001
                # Deliberately broad: one object failing to fetch must not
                # abandon the other nineteen. Every failure is reported back
                # in the result rather than discarded.
                errors[norad_id] = str(exc)

    service = OntologyService(session, auto_commit=False)
    added = 0
    updated = 0
    objects: list[dict[str, str]] = []
    for norad_id in WELL_KNOWN_NORAD_IDS:
        domain_object = fetched.get(norad_id)
        if domain_object is None:
            continue
        ontology_object = service.get_space_object_by_norad(norad_id, required=False)
        if ontology_object is None:
            ontology_object = service.create_space_object(
                SpaceObjectCreate(
                    norad_id=norad_id,
                    name=domain_object.name,
                    status="active",
                    metadata_json={
                        "source_model": "TLE",
                        "catalog": "well-known",
                    },
                )
            )
        service.add_element_set(
            norad_id,
            ElementSetCreate(
                line1=domain_object.line1,
                line2=domain_object.line2,
                source=f"catnr:{norad_id}",
                parser_version="sdebris-tle-v1",
            ),
        )
        # Scoped to the caller: looking the row up by object alone meant
        # seeding took over whichever principal -- or the platform -- happened
        # to be tracking it already, instead of adding the caller's own entry.
        monitor = session.scalar(
            select(MonitoredObjectRecord).where(
                MonitoredObjectRecord.space_object_id == ontology_object.id,
                MonitoredObjectRecord.added_by == actor,
            )
        )
        if monitor is None:
            session.add(
                MonitoredObjectRecord(
                    space_object_id=ontology_object.id,
                    added_by=actor,
                )
            )
            added += 1
        else:
            monitor.active = True
            monitor.added_by = actor
            updated += 1
        objects.append({"norad_id": norad_id, "name": domain_object.name})

    session.commit()
    return {
        "requested": len(WELL_KNOWN_NORAD_IDS),
        "added": added,
        "updated": updated,
        "objects": objects,
        "errors": errors,
    }


#: Most objects one refresh asks CelesTrak for. Users can add objects to their
#: own watch lists, so the set is unbounded in principle; each object is one
#: request, and CelesTrak blocks clients that ask too much.
MAX_WATCHED_REFRESH = 200
#: An object saved this recently is not asked for again. CelesTrak publishes
#: new elements about every two hours and blocks clients that re-download
#: unchanged data; the scheduled run comes every six hours.
REFRESH_AFTER = timedelta(hours=12)
#: Pause between requests: one at a time, never a burst.
REQUEST_PAUSE_SEC = 1.0


def refresh_watched_element_sets(
    session: Session,
    client: CelesTrakClient | None = None,
    *,
    limit: int = MAX_WATCHED_REFRESH,
    pause_sec: float = REQUEST_PAUSE_SEC,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Save current elements for every object anyone actively watches.

    The set is read from the database each time, so it follows the watch
    lists: the platform's and every account's. Screenings fall back to these
    saved element sets when the hosted API cannot reach CelesTrak; without a
    refresh a watched object's copy was only as new as the day it was added.

    Objects saved within ``REFRESH_AFTER`` are skipped, and the rest are asked
    for one at a time with a pause between, so a run is never a burst.
    """
    moment = now or datetime.now(timezone.utc)
    last_saved = func.max(ElementSetRecord.ingested_at)
    rows = session.execute(
        select(SpaceObjectRecord.norad_id, last_saved)
        .join(
            MonitoredObjectRecord,
            MonitoredObjectRecord.space_object_id == SpaceObjectRecord.id,
        )
        .outerjoin(ElementSetRecord, ElementSetRecord.space_object_id == SpaceObjectRecord.id)
        .where(MonitoredObjectRecord.active.is_(True))
        .group_by(SpaceObjectRecord.norad_id)
        .order_by(SpaceObjectRecord.norad_id)
    ).all()

    def recent(saved: datetime | None) -> bool:
        if saved is None:
            return False
        saved = saved if saved.tzinfo else saved.replace(tzinfo=timezone.utc)
        return moment - saved < REFRESH_AFTER

    watched = [norad_id for norad_id, _ in rows]
    up_to_date = [norad_id for norad_id, saved in rows if recent(saved)]
    due = [norad_id for norad_id, saved in rows if not recent(saved)]
    skipped = due[limit:]
    due = due[:limit]
    if client is None:
        client = CelesTrakClient(base_url=load_config().ingestion.base_url)

    fetched: dict[str, SpaceObject] = {}
    errors: dict[str, str] = {}
    for index, norad_id in enumerate(due):
        if index and pause_sec:
            sleep(pause_sec)
        try:
            objects = client.fetch_catnr(norad_id)
            if not objects:
                raise ValueError("no GP elements returned")
            fetched[norad_id] = objects[0]
        except Exception as exc:  # noqa: BLE001
            # One object failing must not cost the others their refresh.
            errors[norad_id] = f"{type(exc).__name__}: {exc}"

    service = OntologyService(session, auto_commit=False)
    for norad_id in sorted(fetched):
        obj = fetched[norad_id]
        service.add_element_set(
            norad_id,
            ElementSetCreate(
                line1=obj.line1,
                line2=obj.line2,
                source=f"catnr:{norad_id}",
                parser_version="sdebris-tle-v1",
            ),
        )
    session.commit()
    return {
        "watched": len(watched),
        "refreshed": sorted(fetched),
        "up_to_date": up_to_date,
        "failed": errors,
        "skipped_over_limit": skipped,
    }
