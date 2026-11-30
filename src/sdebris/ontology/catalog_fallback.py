"""Element sets from the database, for when CelesTrak cannot be reached.

The hosted API shares outbound addresses with every other tenant of its
provider, and CelesTrak throttles or blocks such addresses from time to time.
The scheduled screening runs elsewhere and saves every element set it
screens, so the database usually holds a copy only hours old. This module
reads that copy back.

A group is reconstructed from the most recent successful screening run of
that group: its ``input_versions`` name the exact element set used for each
object. Runs saved before the group was recorded carry no
``catalog_group``; they were all screenings of the default group, so they
count as that.

A run whose newest input is far older than the run itself was built on old
data -- in practice the bundled 2024 sample, saved once when CelesTrak was
down -- and is skipped rather than served as the group.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdebris.models import SpaceObject
from sdebris.ontology.enums import ScreeningRunStatus
from sdebris.ontology.orm import ElementSetRecord, ScreeningRunRecord, SpaceObjectRecord

#: Recent runs inspected when looking for one of the requested group. The
#: scheduled screening saves a few runs every three hours, so this reaches
#: back well over a day.
RUNS_TO_SEARCH = 50
#: A run is skipped when even its newest element set is older than this at
#: the time it ran. Freshly fetched debris elements are hours to a few days
#: old; the bundled sample is years old.
MAX_INPUT_AGE = timedelta(days=7)


def _to_object(element: ElementSetRecord, name: str) -> SpaceObject:
    return SpaceObject(
        norad_id=element.space_object.norad_id,
        name=name,
        line1=element.line1,
        line2=element.line2,
    )


def group_from_database(
    session: Session, group: str, default_group: str
) -> tuple[list[SpaceObject], datetime | None]:
    """The objects of the latest successful screening of ``group``.

    Returns the objects and when that run completed, or ``([], None)`` when
    no saved run screened this group.
    """
    runs = session.scalars(
        select(ScreeningRunRecord)
        .where(ScreeningRunRecord.status == ScreeningRunStatus.SUCCEEDED.value)
        .order_by(ScreeningRunRecord.started_at.desc())
        .limit(RUNS_TO_SEARCH)
    )
    for run in runs:
        recorded = (run.configuration or {}).get("catalog_group") or default_group
        if recorded != group or not run.input_versions:
            continue
        ids = [str(value) for value in run.input_versions.values()]
        elements = session.scalars(
            select(ElementSetRecord).where(ElementSetRecord.id.in_(ids))
        ).all()
        objects = [_to_object(e, e.space_object.name) for e in elements]
        if not objects:
            continue
        ran_at = _aware(run.started_at)
        if ran_at - max(o.epoch for o in objects) > MAX_INPUT_AGE:
            continue  # built on old data, such as the bundled sample
        completed = run.completed_at or run.started_at
        return sorted(objects, key=lambda o: o.norad_id), _aware(completed)
    return [], None


def object_from_database(session: Session, norad_id: str) -> SpaceObject | None:
    """The newest saved element set for one object, by epoch."""
    element = session.scalar(
        select(ElementSetRecord)
        .join(SpaceObjectRecord, ElementSetRecord.space_object_id == SpaceObjectRecord.id)
        .where(SpaceObjectRecord.norad_id == str(norad_id))
        .order_by(ElementSetRecord.epoch.desc())
        .limit(1)
    )
    if element is None:
        return None
    return _to_object(element, element.space_object.name)


def _aware(moment: datetime) -> datetime:
    # SQLite hands back naive datetimes even for timezone-aware columns.
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
