from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from gw2bot.core.database import (
    Base,
    EventAutoSignupRecord,
    EventFillPreferenceRecord,
    EventMenteeOptOutRecord,
    EventOccurrenceRecord,
    EventRecord,
    EventReminderRecord,
    EventRunParticipantRecord,
    EventRunRecord,
    EventSignupPreferenceRecord,
    EventSignupRecord,
    EventSnapshotRecord,
    SettingRecord,
    create_database_engine,
    initialize_database,
)
from gw2bot.events.models import (
    AutoSignup,
    AutoSignupChoice,
    Event,
    EventCategory,
    EventOccurrence,
    EventRole,
    EventRun,
    EventRunParticipant,
    EventSignup,
    EventSnapshot,
    EventStatus,
    MenteeStatus,
    PreferenceMode,
    RepeatFrequency,
    RestoredEvent,
    RosterAssignment,
    SNAPSHOT_RETENTION,
    SignupPreference,
    SnapshotKind,
    SnapshotRun,
    settle_mentee,
)

LOGGER = logging.getLogger(__name__)

# The calendar address the posted event footers were last rendered with, kept
# in the bot's own `metadata` table beside the other watermarks. Comparing it
# at startup is what makes a change made while the bot was down - WEB_ENABLED
# flipped, or the base URL edited - reach the messages already posted, while an
# ordinary restart re-edits nothing. A database with no row predates the link,
# so its footers named no calendar.
POSTED_FOOTER_CALENDAR_KEY = "event_footer_calendar_link"
# Stands in for "advertising no calendar" in that row, because the column is
# not nullable and an empty string is a value the link itself can never take.
NO_POSTED_FOOTER_CALENDAR = ""
# Which layout the posted event messages were last rendered with, in the same
# `metadata` table. Bumped when a release changes what every post shows - the
# Requirements section is the first - so the posts already up are re-rendered
# once on the upgrade rather than only when each one's status next moves. A
# database with no row has never been re-rendered for any of them.
POSTED_RENDER_REVISION_KEY = "event_post_render_revision"
POSTED_RENDER_REVISION = "1"


def _serialize_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _serialize_optional_time(value: datetime | None) -> str | None:
    return _serialize_time(value) if value is not None else None


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def _serialize_roles(roles: tuple[EventRole, ...]) -> str:
    return ",".join(role.value for role in roles)


def _parse_roles(value: str) -> tuple[EventRole, ...]:
    return tuple(
        EventRole(entry) for entry in value.split(",") if entry
    )


def _serialize_days(days: tuple[int, ...]) -> str:
    return ",".join(str(day) for day in days)


def _parse_days(value: str) -> tuple[int, ...]:
    return tuple(int(entry) for entry in value.split(",") if entry)


def _serialize_ids(ids: tuple[int, ...]) -> str:
    return ",".join(str(value) for value in ids)


def _serialize_message_refs(refs: tuple[tuple[int, int], ...]) -> str:
    return ",".join(
        f"{channel_id}:{message_id}" for channel_id, message_id in refs
    )


def _parse_message_refs(value: str) -> tuple[tuple[int, int], ...]:
    # Skipped rather than raised on for the same reason as _parse_ids below:
    # one unreadable entry must not make the occurrence unreadable and take
    # the maintenance pass down with it.
    refs: list[tuple[int, int]] = []
    for entry in value.split(","):
        entry = entry.strip()
        if not entry:
            continue
        channel_text, separator, message_text = entry.partition(":")
        if not separator:
            LOGGER.warning("Skipping an unreadable stored announcement")
            continue
        try:
            refs.append((int(channel_text), int(message_text)))
        except ValueError:
            LOGGER.warning("Skipping an unreadable stored announcement")
            continue
    return tuple(refs)


def _parse_ids(value: str) -> tuple[int, ...]:
    # A stored id that is not a number can only come from a hand-edited row.
    # Skip it rather than raising: one bad entry must not make the whole event
    # unreadable, which would take the scheduler's maintenance pass down with
    # it.
    ids: list[int] = []
    for entry in value.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            ids.append(int(entry))
        except ValueError:
            LOGGER.warning("Skipping an unreadable stored role id")
            continue
    return tuple(ids)


def _event_from_record(record: EventRecord) -> Event:
    return Event(
        event_id=record.event_id,
        category=EventCategory(record.category),
        title=record.title,
        description=record.description,
        channel_id=record.channel_id,
        leader_discord_id=record.leader_discord_id,
        start_time=_parse_time(record.start_time),
        duration_minutes=record.duration_minutes,
        repeat_frequency=RepeatFrequency(record.repeat_frequency),
        repeat_days=_parse_days(record.repeat_days),
        cancelled=record.cancelled,
        delete_previous_on_repeat=record.delete_previous_on_repeat,
        ping_role_ids=_parse_ids(record.ping_role_ids),
        requirements=record.requirements,
        mentee_enabled=record.mentee_enabled,
        max_participants=record.max_participants,
        repeat_until=(
            _parse_time(record.repeat_until)
            if record.repeat_until is not None
            else None
        ),
    )


def _occurrence_from_record(
    record: EventOccurrenceRecord,
) -> EventOccurrence:
    return EventOccurrence(
        occurrence_id=record.occurrence_id,
        event_id=record.event_id,
        start_time=_parse_time(record.start_time),
        message_id=record.message_id,
        thread_id=record.thread_id,
        status=EventStatus(record.status),
        channel_id=record.channel_id,
        needs_refresh=record.needs_refresh,
        ping_channel_id=record.ping_channel_id,
        ping_message_id=record.ping_message_id,
        ping_role_ids=_parse_ids(record.ping_role_ids),
        stale_ping_messages=_parse_message_refs(record.stale_ping_messages),
    )


def _signup_from_record(record: EventSignupRecord) -> EventSignup:
    return EventSignup(
        occurrence_id=record.occurrence_id,
        discord_user_id=record.discord_user_id,
        role=EventRole(record.role) if record.role else None,
        assigned_role=(
            EventRole(record.assigned_role) if record.assigned_role else None
        ),
        flex_roles=_parse_roles(record.flex_roles),
        signed_up_at=_parse_time(record.signed_up_at),
        waitlisted=record.waitlisted,
        edit_tokens=record.edit_tokens,
        edit_tokens_updated_at=(
            _parse_time(record.edit_tokens_updated_at)
            if record.edit_tokens_updated_at is not None
            else None
        ),
        mentee=MenteeStatus(record.mentee),
        mentee_requested_at=(
            _parse_time(record.mentee_requested_at)
            if record.mentee_requested_at is not None
            else None
        ),
        fill=record.fill,
    )


def _auto_signup_from_record(record: EventAutoSignupRecord) -> AutoSignup:
    return AutoSignup(
        event_id=record.event_id,
        discord_user_id=record.discord_user_id,
        choice=AutoSignupChoice(record.choice),
        role=EventRole(record.role) if record.role else None,
        flex_roles=_parse_roles(record.flex_roles),
    )


def _settle_mentee(session: Session, occurrence_id: int) -> None:
    """Re-settle an occurrence's mentee slot inside the caller's transaction.

    Called by every write that can move a seat or a claim on the slot: who
    holds it depends on who is seated (see settle_mentee), so a removal, a
    re-seat or a withdrawn claim can each hand it to somebody else. Settling
    here, before the caller commits, means no reader ever sees a roster whose
    slot sits empty while a seated member is waiting for it - whichever
    roster path made the change.

    The event's leader cannot be its mentee, so a claim of theirs is dropped
    here too: leadership can be handed to a member who holds the slot, and a
    claim can race a leader change. Either way the slot goes to the next in
    line rather than staying with the member leading the run.
    """
    records = session.scalars(
        select(EventSignupRecord)
        .where(EventSignupRecord.occurrence_id == occurrence_id)
        .where(EventSignupRecord.mentee != MenteeStatus.NONE.value)
    ).all()
    if not records:
        return
    leader_id = session.scalar(
        select(EventRecord.leader_discord_id)
        .join(
            EventOccurrenceRecord,
            EventOccurrenceRecord.event_id == EventRecord.event_id,
        )
        .where(EventOccurrenceRecord.occurrence_id == occurrence_id)
    )
    claims: list[EventSignupRecord] = []
    for record in records:
        if record.discord_user_id != leader_id:
            claims.append(record)
            continue
        LOGGER.debug(
            "Dropped the leader's claim on the mentee slot; "
            "occurrence_id=%s user_id=%s previous=%s",
            occurrence_id,
            record.discord_user_id,
            record.mentee,
        )
        record.mentee = MenteeStatus.NONE.value
        record.mentee_requested_at = None
    records = claims
    if not records:
        return
    settled = settle_mentee(
        [_signup_from_record(record) for record in records]
    )
    for record in records:
        status = settled[record.discord_user_id]
        if record.mentee == status.value:
            continue
        LOGGER.debug(
            "Settled the mentee slot; occurrence_id=%s user_id=%s "
            "previous=%s status=%s",
            occurrence_id,
            record.discord_user_id,
            record.mentee,
            status.value,
        )
        record.mentee = status.value


def _record_run(
    session: Session,
    occurrence: EventOccurrenceRecord,
    now: datetime,
) -> bool:
    """Copy a finished occurrence into the run history, once.

    Called inside the transaction that marks the occurrence OVER, so every
    path that ends a run records it and none can forget to. A cancelled run is
    never recorded because cancelling deletes the occurrence instead of ending
    it. Neither is one retired before it started - a post somebody deleted
    ahead of the run - because nothing says it was ever played.

    Returns whether a row was written. A run already recorded is left as it
    was first written: OVER is where a run stops, so a second write can only
    be a retry of the same ending.
    """
    event = session.get(EventRecord, occurrence.event_id)
    if event is None or event.cancelled:
        return False
    start = _parse_time(occurrence.start_time)
    if start > now:
        LOGGER.debug(
            "Left a run that never started out of the run history; "
            "occurrence_id=%s",
            occurrence.occurrence_id,
        )
        return False
    started_at = start.timestamp()
    # The occurrence id is paired with the start because SQLite hands a
    # deleted row's id to the next one created, and a run recorded under the
    # old row must not stand in for the new one.
    already_recorded = session.scalar(
        select(EventRunRecord.run_id)
        .where(EventRunRecord.occurrence_id == occurrence.occurrence_id)
        .where(EventRunRecord.started_at == started_at)
        .limit(1)
    )
    if already_recorded is not None:
        return False
    run = EventRunRecord(
        occurrence_id=occurrence.occurrence_id,
        event_id=event.event_id,
        event_created_at=event.created_at,
        category=event.category,
        title=event.title,
        leader_discord_id=event.leader_discord_id,
        requirements=event.requirements,
        mentee_enabled=event.mentee_enabled,
        started_at=started_at,
        ended_at=started_at + event.duration_minutes * 60,
        duration_minutes=event.duration_minutes,
        recorded_at=now.timestamp(),
    )
    session.add(run)
    # The participants are keyed by the run, so its id is needed first.
    session.flush()
    signups = session.scalars(
        select(EventSignupRecord).where(
            EventSignupRecord.occurrence_id == occurrence.occurrence_id
        )
    ).all()
    for signup in signups:
        session.add(
            EventRunParticipantRecord(
                run_id=run.run_id,
                discord_user_id=signup.discord_user_id,
                waitlisted=signup.waitlisted,
                mentee=signup.mentee,
            )
        )
    LOGGER.debug(
        "Recorded a finished event run; occurrence_id=%s event_id=%s "
        "run_id=%s signups=%s seated=%s has_mentee=%s",
        occurrence.occurrence_id,
        event.event_id,
        run.run_id,
        len(signups),
        sum(1 for signup in signups if not signup.waitlisted),
        any(
            signup.mentee == MenteeStatus.MENTEE.value for signup in signups
        ),
    )
    return True


def _run_from_record(
    record: EventRunRecord,
    participants: Sequence[EventRunParticipantRecord],
) -> EventRun:
    return EventRun(
        run_id=record.run_id,
        occurrence_id=record.occurrence_id,
        event_id=record.event_id,
        event_created_at=record.event_created_at,
        category=record.category,
        title=record.title,
        leader_discord_id=record.leader_discord_id,
        requirements=record.requirements,
        mentee_enabled=record.mentee_enabled,
        started_at=record.started_at,
        ended_at=record.ended_at,
        duration_minutes=record.duration_minutes,
        participants=tuple(
            EventRunParticipant(
                discord_user_id=participant.discord_user_id,
                waitlisted=participant.waitlisted,
                mentee=_parse_mentee(participant.mentee),
            )
            for participant in participants
        ),
    )


def _parse_mentee(value: str) -> MenteeStatus:
    # History outlives the release that wrote it, so a claim this release
    # does not know reads as no claim rather than making the run unreadable.
    try:
        return MenteeStatus(value)
    except ValueError:
        LOGGER.warning("Skipping an unreadable stored mentee claim")
        return MenteeStatus.NONE


def _row_values(record: Base) -> dict[str, Any]:
    """A stored row as its column values, which is how a snapshot keeps it."""
    return {
        column.key: getattr(record, column.key)
        for column in record.__table__.columns
    }


def _known_values(
    record_type: type[Base],
    values: dict[str, Any],
    **overrides: Any,
) -> dict[str, Any]:
    # A column a later release dropped is left out rather than refused, so a
    # snapshot taken before an upgrade can still be restored after it.
    known = {column.key for column in record_type.__table__.columns}
    kept = {key: value for key, value in values.items() if key in known}
    return {**kept, **overrides}


# The rows a deletion removes for an event as a whole rather than for one of
# its runs, by the key a deletion snapshot keeps them under.
_PER_EVENT_RECORDS = (
    ("auto_signups", EventAutoSignupRecord),
    ("preferences", EventSignupPreferenceRecord),
    ("mentee_opt_outs", EventMenteeOptOutRecord),
    ("fill_preferences", EventFillPreferenceRecord),
)


def _delete_occurrence_dependents(session: Session, occurrence_ids: Sequence[int]) -> None:
    for record_type in (EventSignupRecord, EventReminderRecord):
        session.execute(delete(record_type).where(
            record_type.occurrence_id.in_(occurrence_ids)
        ))


def _delete_event_preferences(session: Session, event_id: int) -> None:
    # Remembered roles and mentee answers serve future runs, so they go with
    # automatic signups when an event is deleted or retired.
    for _, record_type in _PER_EVENT_RECORDS:
        session.execute(delete(record_type).where(record_type.event_id == event_id))


def _deletion_payload(
    session: Session,
    event: EventRecord,
    occurrence_ids: Sequence[int],
) -> dict[str, Any]:
    """Everything a deletion is about to remove, for a snapshot to put back.

    The removed runs are kept by their start alone: a restored run comes back
    as a new row with no message, because the deletion takes its post down.
    Their sign-ups and the reminders they had already handled go with them,
    so a restored run neither loses its roster nor pings it twice.
    """
    runs: list[dict[str, Any]] = []
    if occurrence_ids:
        for occurrence in session.scalars(
            select(EventOccurrenceRecord)
            .where(EventOccurrenceRecord.occurrence_id.in_(occurrence_ids))
            .order_by(EventOccurrenceRecord.start_time)
        ).all():
            runs.append(
                {
                    "start_time": occurrence.start_time,
                    "signups": [
                        _row_values(signup)
                        for signup in session.scalars(
                            select(EventSignupRecord).where(
                                EventSignupRecord.occurrence_id
                                == occurrence.occurrence_id
                            )
                        ).all()
                    ],
                    "reminders": [
                        _row_values(reminder)
                        for reminder in session.scalars(
                            select(EventReminderRecord).where(
                                EventReminderRecord.occurrence_id
                                == occurrence.occurrence_id
                            )
                        ).all()
                    ],
                }
            )
    per_event: dict[str, list[dict[str, Any]]] = {}
    for key, record_type in _PER_EVENT_RECORDS:
        per_event[key] = [
            _row_values(record)
            for record in session.scalars(
                select(record_type).where(
                    record_type.event_id == event.event_id
                )
            ).all()
        ]
    return {"event": _row_values(event), "runs": runs, **per_event}


def _keep_snapshot(
    session: Session,
    event_id: int,
    kind: SnapshotKind,
    payload: dict[str, Any],
    now: datetime,
) -> None:
    # Merged, so the change replaces whatever the event's last one was: only
    # the most recent change can be undone.
    session.merge(
        EventSnapshotRecord(
            event_id=event_id,
            kind=kind.value,
            taken_at=_serialize_time(now),
            payload=json.dumps(payload, separators=(",", ":")),
        )
    )
    LOGGER.debug(
        "Kept an event snapshot; event_id=%s kind=%s runs=%s",
        event_id,
        kind.value,
        len(payload.get("runs", ())),
    )


def _drop_snapshot(session: Session, event_id: int) -> None:
    session.execute(
        delete(EventSnapshotRecord).where(
            EventSnapshotRecord.event_id == event_id
        )
    )


def _read_snapshot(record: EventSnapshotRecord) -> EventSnapshot | None:
    # A snapshot nothing can read is skipped rather than raised on, so one
    # bad row cannot take the restore autocomplete or command down with it.
    try:
        payload = json.loads(record.payload)
        runs = payload.get("runs", [])
        return EventSnapshot(
            kind=SnapshotKind(record.kind),
            taken_at=_parse_time(record.taken_at),
            event=_event_from_record(
                EventRecord(**_known_values(EventRecord, payload["event"]))
            ),
            removed_runs=tuple(
                sorted(
                    (
                        SnapshotRun(
                            start_time=_parse_time(run["start_time"]),
                            signups=len(run["signups"]),
                        )
                        for run in runs
                    ),
                    key=lambda run: run.start_time,
                )
            ),
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        LOGGER.warning(
            "Skipping an unreadable event snapshot; event_id=%s",
            record.event_id,
        )
        return None


class EventStore:
    def __init__(self, database_path: str):
        LOGGER.debug("Opening event store")
        self._engine = create_database_engine(database_path)
        initialize_database(self._engine)
        self._sessions = sessionmaker(self._engine, expire_on_commit=False)
        LOGGER.debug("Event store initialized")

    def close(self) -> None:
        LOGGER.debug("Closing event store")
        self._engine.dispose()

    def create_event(
        self,
        *,
        category: EventCategory,
        title: str,
        description: str,
        channel_id: int,
        leader_discord_id: int,
        start_time: datetime,
        duration_minutes: int,
        repeat_frequency: RepeatFrequency,
        repeat_days: tuple[int, ...],
        delete_previous_on_repeat: bool = False,
        ping_role_ids: tuple[int, ...] = (),
        requirements: str = "",
        mentee_enabled: bool = False,
        max_participants: int | None = None,
        repeat_until: datetime | None = None,
        now: datetime | None = None,
    ) -> Event:
        created_at = now if now is not None else datetime.now(UTC)
        with self._sessions() as session:
            record = EventRecord(
                category=category.value,
                title=title,
                description=description,
                channel_id=channel_id,
                leader_discord_id=leader_discord_id,
                start_time=_serialize_time(start_time),
                duration_minutes=duration_minutes,
                repeat_frequency=repeat_frequency.value,
                repeat_days=_serialize_days(repeat_days),
                created_at=_serialize_time(created_at),
                cancelled=False,
                delete_previous_on_repeat=delete_previous_on_repeat,
                ping_role_ids=_serialize_ids(ping_role_ids),
                requirements=requirements,
                mentee_enabled=mentee_enabled,
                max_participants=max_participants,
                repeat_until=_serialize_optional_time(repeat_until),
            )
            # SQLite hands the highest deleted id to the next row, which would
            # give a new event the id of one `/event restore` can still put
            # back. A deleted event keeps its id while its snapshot does.
            held = session.scalar(
                select(func.max(EventSnapshotRecord.event_id)).where(
                    EventSnapshotRecord.kind == SnapshotKind.DELETE.value
                )
            )
            if held is not None:
                newest = session.scalar(select(func.max(EventRecord.event_id)))
                if newest is None or held >= newest:
                    record.event_id = held + 1
            session.add(record)
            session.commit()
            LOGGER.debug(
                "Created event; event_id=%s category=%s repeat=%s "
                "title_characters=%s ping_roles=%s mentee_enabled=%s "
                "max_participants=%s ends=%s",
                record.event_id,
                category.value,
                repeat_frequency.value,
                len(title),
                len(ping_role_ids),
                mentee_enabled,
                max_participants,
                repeat_until is not None,
            )
            return _event_from_record(record)

    def update_event(
        self,
        *,
        event_id: int,
        category: EventCategory,
        title: str,
        description: str,
        channel_id: int,
        leader_discord_id: int,
        start_time: datetime,
        duration_minutes: int,
        repeat_frequency: RepeatFrequency,
        repeat_days: tuple[int, ...],
        delete_previous_on_repeat: bool = False,
        ping_role_ids: tuple[int, ...] = (),
        requirements: str = "",
        mentee_enabled: bool = False,
        max_participants: int | None = None,
        repeat_until: datetime | None = None,
        remember_previous: bool = False,
        consume_snapshot: bool = False,
        now: datetime | None = None,
    ) -> Event:
        """Save an event's details.

        ``remember_previous`` keeps the row as it stood before as the event's
        snapshot, for `/event restore` to put back, when the save changes it:
        a save that changes nothing must not replace an edit that can still
        be undone. ``consume_snapshot`` drops the snapshot instead, for the
        save that puts it back. Neither touches it otherwise.
        """
        with self._sessions() as session:
            record = session.get(EventRecord, event_id)
            if record is None:
                raise ValueError(f"Unknown event {event_id}")
            previous = _row_values(record)
            leader_changed = record.leader_discord_id != leader_discord_id
            record.category = category.value
            record.title = title
            record.description = description
            record.channel_id = channel_id
            record.leader_discord_id = leader_discord_id
            record.start_time = _serialize_time(start_time)
            record.duration_minutes = duration_minutes
            record.repeat_frequency = repeat_frequency.value
            record.repeat_days = _serialize_days(repeat_days)
            record.delete_previous_on_repeat = delete_previous_on_repeat
            record.ping_role_ids = _serialize_ids(ping_role_ids)
            record.requirements = requirements
            record.mentee_enabled = mentee_enabled
            record.max_participants = max_participants
            record.repeat_until = _serialize_optional_time(repeat_until)
            if leader_changed:
                # The new leader may hold, or be waiting for, the mentee slot
                # on a run still to come. The slot is settled again on each of
                # them, which drops that claim and hands the slot on.
                for occurrence_id in session.scalars(
                    select(EventOccurrenceRecord.occurrence_id)
                    .where(EventOccurrenceRecord.event_id == event_id)
                    .where(
                        EventOccurrenceRecord.status != EventStatus.OVER.value
                    )
                ).all():
                    _settle_mentee(session, occurrence_id)
            remembered = (
                remember_previous
                and not consume_snapshot
                and _row_values(record) != previous
            )
            if consume_snapshot:
                _drop_snapshot(session, event_id)
            if remembered:
                _keep_snapshot(
                    session,
                    event_id,
                    SnapshotKind.EDIT,
                    {"event": previous},
                    now if now is not None else datetime.now(UTC),
                )
            session.commit()
            LOGGER.debug(
                "Updated event; event_id=%s category=%s repeat=%s "
                "title_characters=%s ping_roles=%s mentee_enabled=%s "
                "max_participants=%s ends=%s snapshot_kept=%s "
                "snapshot_consumed=%s",
                event_id,
                category.value,
                repeat_frequency.value,
                len(title),
                len(ping_role_ids),
                mentee_enabled,
                max_participants,
                repeat_until is not None,
                remembered,
                consume_snapshot,
            )
            return _event_from_record(record)

    def create_occurrence(
        self,
        event_id: int,
        start_time: datetime,
    ) -> EventOccurrence:
        with self._sessions() as session:
            record = EventOccurrenceRecord(
                event_id=event_id,
                start_time=_serialize_time(start_time),
                message_id=None,
                thread_id=None,
                status=EventStatus.OPEN.value,
            )
            session.add(record)
            session.commit()
            LOGGER.debug(
                "Created event occurrence; event_id=%s occurrence_id=%s",
                event_id,
                record.occurrence_id,
            )
            return _occurrence_from_record(record)

    def set_occurrence_message(
        self,
        occurrence_id: int,
        channel_id: int,
        message_id: int,
        thread_id: int | None,
    ) -> None:
        # The channel is stored with the message, because that pair is what any
        # later edit or delete has to address; the event's channel can move on.
        with self._sessions() as session:
            record = session.get(EventOccurrenceRecord, occurrence_id)
            if record is None:
                raise ValueError(f"Unknown event occurrence {occurrence_id}")
            record.channel_id = channel_id
            record.message_id = message_id
            record.thread_id = thread_id
            # This is the write that says the occurrence has a fresh post, so
            # any announcement recorded against the previous one no longer
            # describes it. A channel move clears the pair here and the new
            # announcement, if there is one, is recorded after it is sent. The
            # leftover pair is deliberately untouched: it holds a removal that
            # is still owed and has nothing to do with the post going up.
            record.ping_channel_id = None
            record.ping_message_id = None
            record.ping_role_ids = ""
            session.commit()
        LOGGER.debug(
            "Stored occurrence message; occurrence_id=%s has_thread=%s",
            occurrence_id,
            thread_id is not None,
        )

    def set_occurrence_ping_message(
        self,
        occurrence_id: int,
        channel_id: int,
        message_id: int,
        role_ids: tuple[int, ...],
    ) -> None:
        """Record the announcement that pinged an occurrence's roles.

        Stored so the occurrence's own lifecycle removes it: an announcement
        links to the event's message, so one left behind by a delete, a move
        or a cancellation points at nothing. The roles come with it because
        they are what was actually delivered, which a later correction has to
        keep.
        """
        with self._sessions() as session:
            record = session.get(EventOccurrenceRecord, occurrence_id)
            if record is None:
                raise ValueError(f"Unknown event occurrence {occurrence_id}")
            record.ping_channel_id = channel_id
            record.ping_message_id = message_id
            record.ping_role_ids = _serialize_ids(role_ids)
            session.commit()
        LOGGER.debug(
            "Stored occurrence ping announcement; occurrence_id=%s "
            "pinged_roles=%s",
            occurrence_id,
            len(role_ids),
        )

    def clear_occurrence_ping_message(self, occurrence_id: int) -> None:
        """Forget an announcement that is no longer standing.

        Called once the announcement has actually been removed, so a later
        delete does not chase a message that has already gone.
        """
        with self._sessions() as session:
            record = session.get(EventOccurrenceRecord, occurrence_id)
            if record is None:
                raise ValueError(f"Unknown event occurrence {occurrence_id}")
            record.ping_channel_id = None
            record.ping_message_id = None
            record.ping_role_ids = ""
            session.commit()
        LOGGER.debug(
            "Cleared occurrence ping announcement; occurrence_id=%s",
            occurrence_id,
        )

    def add_occurrence_stale_ping_message(
        self,
        occurrence_id: int,
        channel_id: int,
        message_id: int,
    ) -> None:
        """Keep an announcement whose removal was refused, for a later try.

        A channel move claims the announcement columns for the replacement it
        just sent, so a deletion that failed has nowhere else to be
        remembered - and the announcement would outlive the message it points
        at with nothing left to find it.

        Added to what is already owed rather than replacing it. A move that
        fails because the bot has lost a permission in the ping channel fails
        again on the next move, and keeping only the newest would leave the
        earlier announcement standing with nothing left to find it. The same
        message is never kept twice.
        """
        with self._sessions() as session:
            record = session.get(EventOccurrenceRecord, occurrence_id)
            if record is None:
                raise ValueError(f"Unknown event occurrence {occurrence_id}")
            kept = _parse_message_refs(record.stale_ping_messages)
            if (channel_id, message_id) not in kept:
                kept = (*kept, (channel_id, message_id))
                record.stale_ping_messages = _serialize_message_refs(kept)
                session.commit()
            outstanding = len(kept)
        LOGGER.debug(
            "Kept an event ping announcement for removal; occurrence_id=%s "
            "outstanding=%s",
            occurrence_id,
            outstanding,
        )

    def remove_occurrence_stale_ping_message(
        self,
        occurrence_id: int,
        channel_id: int,
        message_id: int,
    ) -> None:
        """Forget one leftover announcement that has now been removed.

        Only the pair named is dropped, so a removal that succeeded does not
        take the ones still owed beside it with it.
        """
        with self._sessions() as session:
            record = session.get(EventOccurrenceRecord, occurrence_id)
            if record is None:
                raise ValueError(f"Unknown event occurrence {occurrence_id}")
            kept = tuple(
                ref
                for ref in _parse_message_refs(record.stale_ping_messages)
                if ref != (channel_id, message_id)
            )
            record.stale_ping_messages = _serialize_message_refs(kept)
            session.commit()
            outstanding = len(kept)
        LOGGER.debug(
            "Removed a leftover event ping announcement; occurrence_id=%s "
            "outstanding=%s",
            occurrence_id,
            outstanding,
        )

    def set_occurrence_start_time(
        self,
        occurrence_id: int,
        start_time: datetime,
    ) -> None:
        with self._sessions() as session:
            record = session.get(EventOccurrenceRecord, occurrence_id)
            if record is None:
                raise ValueError(f"Unknown event occurrence {occurrence_id}")
            record.start_time = _serialize_time(start_time)
            session.commit()
        LOGGER.debug(
            "Rescheduled occurrence; occurrence_id=%s",
            occurrence_id,
        )

    def set_occurrence_status(
        self,
        occurrence_id: int,
        status: EventStatus,
        now: datetime | None = None,
    ) -> None:
        """Store an occurrence's status, recording the run when it ends.

        ``now`` only matters for OVER: a run retired before it started is
        left out of the run history, and this is the moment that is judged
        against.
        """
        current_time = now if now is not None else datetime.now(UTC)
        with self._sessions() as session:
            record = session.get(EventOccurrenceRecord, occurrence_id)
            if record is None:
                raise ValueError(f"Unknown event occurrence {occurrence_id}")
            record.status = status.value
            recorded = status is EventStatus.OVER and _record_run(
                session, record, current_time
            )
            session.commit()
        LOGGER.debug(
            "Updated occurrence status; occurrence_id=%s status=%s "
            "run_recorded=%s",
            occurrence_id,
            status.value,
            recorded,
        )

    def set_occurrence_needs_refresh(
        self,
        occurrence_id: int,
        needs_refresh: bool,
    ) -> None:
        with self._sessions() as session:
            record = session.get(EventOccurrenceRecord, occurrence_id)
            if record is None:
                raise ValueError(f"Unknown event occurrence {occurrence_id}")
            record.needs_refresh = needs_refresh
            session.commit()
        LOGGER.debug(
            "Updated occurrence refresh flag; occurrence_id=%s "
            "needs_refresh=%s",
            occurrence_id,
            needs_refresh,
        )

    def mark_posted_occurrences_for_refresh(self) -> int:
        """Flag every live posted occurrence for a re-render.

        The maintenance pass only refreshes an occurrence whose status has
        moved or which is already dirty, so a change to what the embed says -
        rather than to the event behind it - has to be announced here. The
        next pass then edits the messages, which keeps every Discord call in
        the one place that owns them. Returns how many were flagged.
        """
        pending = (
            EventOccurrenceRecord.status != EventStatus.OVER.value,
            EventOccurrenceRecord.message_id.is_not(None),
            EventOccurrenceRecord.needs_refresh.is_(False),
        )
        with self._sessions() as session:
            marked = session.scalar(
                select(func.count())
                .select_from(EventOccurrenceRecord)
                .where(*pending)
            )
            session.execute(
                update(EventOccurrenceRecord)
                .where(*pending)
                .values(needs_refresh=True)
            )
            session.commit()
        LOGGER.debug(
            "Flagged posted occurrences for a refresh; occurrences=%s",
            marked,
        )
        return marked or 0

    def reconcile_posted_footers(self, calendar_url: str | None) -> int:
        """Flag the posted events whose footer names the wrong calendar.

        Called at startup and on every settings change, because either can
        move the address the footer carries: `/settings web_base_url` while
        the bot runs, and `WEB_ENABLED` - which is bootstrap-only - across the
        restart that applies it. The address last rendered is stored rather
        than a version marker, so the comparison covers a change made while
        the bot was down and an ordinary restart re-edits nothing. Returns how
        many occurrences were flagged.
        """
        advertised = (
            calendar_url
            if calendar_url is not None
            else NO_POSTED_FOOTER_CALENDAR
        )
        with self._sessions() as session:
            record = session.get(SettingRecord, POSTED_FOOTER_CALENDAR_KEY)
            # No row means a database whose footers were rendered before the
            # link existed, which is the same as advertising no calendar.
            rendered = (
                record.value
                if record is not None
                else NO_POSTED_FOOTER_CALENDAR
            )
        if rendered == advertised:
            LOGGER.debug("Posted event footers already name this calendar")
            return 0
        # Flagged before the row is written, so a crash between the two leaves
        # work a later pass repeats rather than work nobody does.
        marked = self.mark_posted_occurrences_for_refresh()
        with self._sessions.begin() as session:
            session.merge(
                SettingRecord(
                    key=POSTED_FOOTER_CALENDAR_KEY,
                    value=advertised,
                )
            )
        LOGGER.info(
            "Posted event footers now name a different calendar; "
            "advertised=%s occurrences=%s",
            bool(calendar_url),
            marked,
        )
        return marked

    def reconcile_posted_render_revision(self) -> int:
        """Flag the posted events rendered before the current layout.

        Called at startup. Only a release that bumps POSTED_RENDER_REVISION
        flags anything, so an ordinary restart re-edits nothing. Returns how
        many occurrences were flagged.
        """
        with self._sessions() as session:
            record = session.get(SettingRecord, POSTED_RENDER_REVISION_KEY)
            rendered = record.value if record is not None else None
        if rendered == POSTED_RENDER_REVISION:
            LOGGER.debug("Posted events already use the current layout")
            return 0
        # Flagged before the row is written, so a crash between the two leaves
        # work a later pass repeats rather than work nobody does.
        marked = self.mark_posted_occurrences_for_refresh()
        with self._sessions.begin() as session:
            session.merge(
                SettingRecord(
                    key=POSTED_RENDER_REVISION_KEY,
                    value=POSTED_RENDER_REVISION,
                )
            )
        LOGGER.info(
            "Posted events are re-rendered for a new layout; revision=%s "
            "occurrences=%s",
            POSTED_RENDER_REVISION,
            marked,
        )
        return marked

    def get_event(self, event_id: int) -> Event | None:
        with self._sessions() as session:
            record = session.get(EventRecord, event_id)
            return _event_from_record(record) if record is not None else None

    def get_occurrence(self, occurrence_id: int) -> EventOccurrence | None:
        with self._sessions() as session:
            record = session.get(EventOccurrenceRecord, occurrence_id)
            return (
                _occurrence_from_record(record)
                if record is not None
                else None
            )

    def get_posted_unfinished_occurrences(self) -> list[EventOccurrence]:
        with self._sessions() as session:
            records = session.scalars(
                select(EventOccurrenceRecord)
                .where(EventOccurrenceRecord.status != EventStatus.OVER.value)
                .where(EventOccurrenceRecord.message_id.is_not(None))
                .order_by(EventOccurrenceRecord.occurrence_id)
            ).all()
            return [_occurrence_from_record(record) for record in records]

    def get_occurrences_with_stale_announcements(
        self,
    ) -> list[EventOccurrence]:
        """Every occurrence that still owes an announcement removal.

        Deliberately not filtered by status: an occurrence that reached OVER
        leaves get_posted_unfinished_occurrences(), so a removal Discord was
        still refusing on the pass that ended the event would never be tried
        again. The work outlives the occurrence's own lifecycle, so the query
        that finds it has to as well.
        """
        with self._sessions() as session:
            records = session.scalars(
                select(EventOccurrenceRecord)
                .where(EventOccurrenceRecord.stale_ping_messages != "")
                .order_by(EventOccurrenceRecord.occurrence_id)
            ).all()
            return [_occurrence_from_record(record) for record in records]

    def get_unposted_occurrences(self) -> list[EventOccurrence]:
        with self._sessions() as session:
            records = session.scalars(
                select(EventOccurrenceRecord)
                .where(EventOccurrenceRecord.message_id.is_(None))
                .order_by(EventOccurrenceRecord.occurrence_id)
            ).all()
            return [_occurrence_from_record(record) for record in records]

    def get_event_occurrences(self, event_id: int) -> list[EventOccurrence]:
        with self._sessions() as session:
            records = session.scalars(
                select(EventOccurrenceRecord)
                .where(EventOccurrenceRecord.event_id == event_id)
                .order_by(EventOccurrenceRecord.start_time)
            ).all()
            return [_occurrence_from_record(record) for record in records]

    def get_active_events(self) -> list[Event]:
        with self._sessions() as session:
            # A correlated EXISTS keeps this to a single query with no
            # per-id bound parameters, so it does not hit SQLite's variable
            # limit no matter how many events have accumulated.
            has_active_occurrence = (
                select(EventOccurrenceRecord.occurrence_id)
                .where(
                    EventOccurrenceRecord.event_id == EventRecord.event_id
                )
                .where(
                    EventOccurrenceRecord.status != EventStatus.OVER.value
                )
                .exists()
            )
            records = session.scalars(
                select(EventRecord)
                .where(has_active_occurrence)
                .where(EventRecord.cancelled.is_(False))
                .order_by(EventRecord.event_id.desc())
            ).all()
            return [_event_from_record(record) for record in records]

    def get_occurrences_between(
        self,
        start: datetime,
        end: datetime,
    ) -> list[tuple[Event, EventOccurrence]]:
        # Stored times share one UTC ISO format, so string comparison
        # matches chronological order.
        with self._sessions() as session:
            rows = session.execute(
                select(EventRecord, EventOccurrenceRecord)
                .join(
                    EventOccurrenceRecord,
                    EventOccurrenceRecord.event_id == EventRecord.event_id,
                )
                .where(
                    EventOccurrenceRecord.start_time
                    >= _serialize_time(start)
                )
                .where(EventOccurrenceRecord.start_time < _serialize_time(end))
                .where(EventRecord.cancelled.is_(False))
                .order_by(EventOccurrenceRecord.start_time)
            ).all()
            results = [
                (
                    _event_from_record(event_record),
                    _occurrence_from_record(occurrence_record),
                )
                for event_record, occurrence_record in rows
            ]
        LOGGER.debug(
            "Fetched calendar occurrences; matched=%s",
            len(results),
        )
        return results

    def get_signups_between(
        self,
        start: datetime,
        end: datetime,
    ) -> dict[int, list[EventSignup]]:
        """Signups for every occurrence ``get_occurrences_between`` returns.

        Joining on the same window fetches them in one query instead of one
        per occurrence, and passes no per-id bound parameters, so it cannot
        hit SQLite's variable limit however many occurrences are in range.
        """
        with self._sessions() as session:
            records = session.scalars(
                select(EventSignupRecord)
                .join(
                    EventOccurrenceRecord,
                    EventOccurrenceRecord.occurrence_id
                    == EventSignupRecord.occurrence_id,
                )
                .join(
                    EventRecord,
                    EventRecord.event_id == EventOccurrenceRecord.event_id,
                )
                .where(
                    EventOccurrenceRecord.start_time >= _serialize_time(start)
                )
                .where(
                    EventOccurrenceRecord.start_time < _serialize_time(end)
                )
                .where(EventRecord.cancelled.is_(False))
                .order_by(
                    EventSignupRecord.signed_up_at,
                    EventSignupRecord.discord_user_id,
                )
            ).all()
            signups: dict[int, list[EventSignup]] = {}
            for record in records:
                signups.setdefault(record.occurrence_id, []).append(
                    _signup_from_record(record)
                )
        LOGGER.debug(
            "Fetched calendar signups; occurrences=%s",
            len(signups),
        )
        return signups

    def get_latest_occurrence_starts(self) -> dict[int, datetime]:
        """Newest occurrence start time for every event that has one.

        Stored times share one UTC ISO format, so MAX over the string column
        matches the chronological maximum. One grouped query replaces loading
        each event's full occurrence history just to read its last row.
        """
        with self._sessions() as session:
            rows = session.execute(
                select(
                    EventOccurrenceRecord.event_id,
                    func.max(EventOccurrenceRecord.start_time),
                ).group_by(EventOccurrenceRecord.event_id)
            ).all()
            starts = {
                event_id: _parse_time(start_time)
                for event_id, start_time in rows
                if start_time is not None
            }
        LOGGER.debug(
            "Fetched latest occurrence starts; events=%s",
            len(starts),
        )
        return starts

    def get_event_runs(self, since: float, until: float) -> list[EventRun]:
        """Every recorded run that ended inside a window, oldest first.

        Each carries its roster as it stood at the end. The roster rows are
        read with the same window rather than by run id, so the read passes
        no per-run bound parameters however many runs the window holds.
        """
        in_window = (
            EventRunRecord.ended_at >= since,
            EventRunRecord.ended_at <= until,
        )
        with self._sessions() as session:
            records = session.scalars(
                select(EventRunRecord)
                .where(*in_window)
                .order_by(EventRunRecord.ended_at, EventRunRecord.run_id)
            ).all()
            participants: dict[int, list[EventRunParticipantRecord]] = {}
            for participant in session.scalars(
                select(EventRunParticipantRecord)
                .join(
                    EventRunRecord,
                    EventRunRecord.run_id == EventRunParticipantRecord.run_id,
                )
                .where(*in_window)
                .order_by(
                    EventRunParticipantRecord.run_id,
                    EventRunParticipantRecord.discord_user_id,
                )
            ).all():
                participants.setdefault(participant.run_id, []).append(
                    participant
                )
            runs = [
                _run_from_record(record, participants.get(record.run_id, []))
                for record in records
            ]
        LOGGER.debug(
            "Fetched recorded event runs; runs=%s participants=%s",
            len(runs),
            sum(len(run.participants) for run in runs),
        )
        return runs

    def get_mentee_completions(self, until: float) -> dict[int, int]:
        """How many recorded runs each member has held the mentee slot on.

        Counted over the whole history up to ``until`` rather than one
        window, because how far a mentee has come is not a question about a
        week. One grouped query, keyed by member.
        """
        with self._sessions() as session:
            rows = session.execute(
                select(
                    EventRunParticipantRecord.discord_user_id,
                    func.count(),
                )
                .join(
                    EventRunRecord,
                    EventRunRecord.run_id == EventRunParticipantRecord.run_id,
                )
                .where(
                    EventRunParticipantRecord.mentee
                    == MenteeStatus.MENTEE.value
                )
                .where(EventRunRecord.ended_at <= until)
                .group_by(EventRunParticipantRecord.discord_user_id)
            ).all()
            completions = {user_id: count for user_id, count in rows}
        LOGGER.debug(
            "Fetched mentee completions; members=%s runs=%s",
            len(completions),
            sum(completions.values()),
        )
        return completions

    def get_handled_reminder_offsets(self, occurrence_id: int) -> set[int]:
        with self._sessions() as session:
            offsets = session.scalars(
                select(EventReminderRecord.offset_minutes).where(
                    EventReminderRecord.occurrence_id == occurrence_id
                )
            ).all()
            return set(offsets)

    def mark_reminders_handled(
        self,
        occurrence_id: int,
        offset_minutes: Sequence[int],
        now: datetime | None = None,
    ) -> None:
        # Idempotent: a reminder already recorded is left alone, so a caller
        # never has to check first and a concurrent pass cannot collide on the
        # primary key.
        if not offset_minutes:
            return
        handled_at = now if now is not None else datetime.now(UTC)
        added = 0
        with self._sessions() as session:
            for offset in offset_minutes:
                existing = session.get(
                    EventReminderRecord,
                    (occurrence_id, offset),
                )
                if existing is not None:
                    continue
                session.add(
                    EventReminderRecord(
                        occurrence_id=occurrence_id,
                        offset_minutes=offset,
                        handled_at=_serialize_time(handled_at),
                    )
                )
                added += 1
            session.commit()
        LOGGER.debug(
            "Recorded handled event reminders; occurrence_id=%s recorded=%s "
            "already_recorded=%s",
            occurrence_id,
            added,
            len(offset_minutes) - added,
        )

    def delete_occurrence(self, occurrence_id: int) -> None:
        with self._sessions() as session:
            _delete_occurrence_dependents(session, [occurrence_id])
            session.execute(
                delete(EventOccurrenceRecord).where(
                    EventOccurrenceRecord.occurrence_id == occurrence_id
                )
            )
            session.commit()
        LOGGER.debug(
            "Deleted event occurrence with its signups; occurrence_id=%s",
            occurrence_id,
        )

    def delete_event(
        self,
        event_id: int,
        *,
        remember: bool = False,
        now: datetime | None = None,
    ) -> None:
        """Remove an event with every run, sign-up and setting it has.

        ``remember`` keeps all of it as the event's snapshot, replacing any
        earlier one, so `/event restore` can put it back. Without it the
        snapshot goes too: an event that is gone has no edit left to undo.
        An event that was already gone keeps whatever snapshot it has.
        """
        with self._sessions() as session:
            occurrence_ids = session.scalars(
                select(EventOccurrenceRecord.occurrence_id).where(
                    EventOccurrenceRecord.event_id == event_id
                )
            ).all()
            record = session.get(EventRecord, event_id)
            payload = (
                _deletion_payload(session, record, occurrence_ids)
                if remember and record is not None
                else None
            )
            if occurrence_ids:
                _delete_occurrence_dependents(session, occurrence_ids)
            _delete_event_preferences(session, event_id)
            session.execute(
                delete(EventOccurrenceRecord).where(
                    EventOccurrenceRecord.event_id == event_id
                )
            )
            session.execute(
                delete(EventRecord).where(EventRecord.event_id == event_id)
            )
            if payload is None:
                # An event already gone leaves its snapshot alone: that is a
                # second confirmation of a deletion that has happened, and
                # the snapshot is what can still undo the first one.
                if record is not None:
                    _drop_snapshot(session, event_id)
            else:
                _keep_snapshot(
                    session,
                    event_id,
                    SnapshotKind.DELETE,
                    payload,
                    now if now is not None else datetime.now(UTC),
                )
            session.commit()
        LOGGER.debug(
            "Deleted event with its occurrences and signups; event_id=%s "
            "occurrences=%s remembered=%s",
            event_id,
            len(occurrence_ids),
            payload is not None,
        )

    def retire_event(
        self,
        event_id: int,
        occurrence_ids: Sequence[int],
        *,
        remember: bool = False,
        now: datetime | None = None,
    ) -> None:
        """Remove the listed runs of an event and keep the rest as history.

        What `/event delete` does to an event that has already put runs on.
        The listed occurrences go the way ``delete_event`` takes them, with
        their signups and their reminders; everything left is a run that
        happened and still has its post, so those rows stay - and the event
        row with them, because the calendar reads an occurrence through its
        event and would lose the run without it.

        What stays is marked OVER, because the maintenance pass drives the end
        of a run off the stored status: one still reading as open - a refresh
        that kept failing, or downtime across the run's end - would seed the
        next occurrence of a series nobody can reach any more. The per-event
        auto-signups and remembered roles go with the removed runs, as they do
        on a full deletion: they only ever feed a run still to come. So do the
        members' answers to the mentee question.

        ``remember`` keeps what is removed as the event's snapshot, as
        ``delete_event`` does, unless nothing is: deleting an event that was
        already retired must not replace the snapshot that can bring it back.
        """
        with self._sessions() as session:
            record = session.get(EventRecord, event_id)
            payload = (
                _deletion_payload(session, record, occurrence_ids)
                if remember and record is not None
                else None
            )
            if payload is not None and not any(
                payload[key]
                for key in ("runs", *(key for key, _ in _PER_EVENT_RECORDS))
            ):
                payload = None
            if occurrence_ids:
                _delete_occurrence_dependents(session, occurrence_ids)
                session.execute(
                    delete(EventOccurrenceRecord).where(
                        EventOccurrenceRecord.occurrence_id.in_(
                            occurrence_ids
                        )
                    )
                )
            _delete_event_preferences(session, event_id)
            # Everything the deletes above left behind is kept history, so
            # the retirement is expressed as a predicate rather than an id
            # list: a series with years of runs behind it would otherwise pass
            # one bound parameter per run and hit SQLite's variable limit.
            still_open = (
                EventOccurrenceRecord.status != EventStatus.OVER.value
            )
            retired = session.scalar(
                select(func.count())
                .select_from(EventOccurrenceRecord)
                .where(EventOccurrenceRecord.event_id == event_id)
                .where(still_open)
            )
            # What is left is runs that have finished but whose end the
            # maintenance pass had not caught up with, so they are ended here
            # and recorded as run, the way the pass would have. Read by the
            # same predicate, which binds no per-run ids.
            recorded_at = datetime.now(UTC)
            recorded = sum(
                _record_run(session, record, recorded_at)
                for record in session.scalars(
                    select(EventOccurrenceRecord)
                    .where(EventOccurrenceRecord.event_id == event_id)
                    .where(still_open)
                ).all()
            )
            session.execute(
                update(EventOccurrenceRecord)
                .where(EventOccurrenceRecord.event_id == event_id)
                .where(still_open)
                .values(
                    status=EventStatus.OVER.value,
                    # Nothing refreshes these posts again, so a flag left set
                    # would describe work no pass is coming to do.
                    needs_refresh=False,
                )
            )
            if payload is not None:
                _keep_snapshot(
                    session,
                    event_id,
                    SnapshotKind.DELETE,
                    payload,
                    now if now is not None else datetime.now(UTC),
                )
            session.commit()
        LOGGER.debug(
            "Retired event, keeping the runs it has finished; event_id=%s "
            "occurrences_removed=%s occurrences_retired=%s runs_recorded=%s "
            "remembered=%s",
            event_id,
            len(occurrence_ids),
            retired,
            recorded,
            payload is not None,
        )

    def get_snapshot(
        self,
        event_id: int,
        now: datetime | None = None,
    ) -> EventSnapshot | None:
        """The change to an event `/event restore` can still undo, if any."""
        current_time = now if now is not None else datetime.now(UTC)
        with self._sessions() as session:
            record = session.scalars(
                select(EventSnapshotRecord)
                .where(EventSnapshotRecord.event_id == event_id)
                .where(
                    EventSnapshotRecord.taken_at
                    >= _serialize_time(current_time - SNAPSHOT_RETENTION)
                )
            ).first()
            return _read_snapshot(record) if record is not None else None

    def get_snapshots(
        self,
        now: datetime | None = None,
    ) -> list[EventSnapshot]:
        """Every change `/event restore` can still undo, newest first."""
        current_time = now if now is not None else datetime.now(UTC)
        with self._sessions() as session:
            records = session.scalars(
                select(EventSnapshotRecord)
                .where(
                    EventSnapshotRecord.taken_at
                    >= _serialize_time(current_time - SNAPSHOT_RETENTION)
                )
                .order_by(EventSnapshotRecord.taken_at.desc())
            ).all()
            snapshots = [_read_snapshot(record) for record in records]
        return [snapshot for snapshot in snapshots if snapshot is not None]

    def restore_deleted_event(
        self,
        event_id: int,
        now: datetime | None = None,
    ) -> RestoredEvent | None:
        """Put back the event a deletion took down, and drop its snapshot.

        The event row comes back as it was, with its id and creation time, so
        its run history is still read as its own - unless the deletion kept
        the row for the runs it had already put on, which then stays. Each
        removed run still live at ``now`` comes back as a new row with no
        message, flagged so the maintenance pass posts it if the caller does
        not, with its sign-ups and the reminders it had already handled. The
        runs that finished while the event was gone are left out. Automatic
        sign-ups, remembered roles and mentee answers come back too, without
        overwriting any a member has given since.

        Returns None, changing nothing, when there is no deletion left to
        undo or the event does not repeat and its run is over. Raises
        ValueError when the event's id belongs to another event.
        """
        current_time = now if now is not None else datetime.now(UTC)
        with self._sessions() as session:
            record = session.get(EventSnapshotRecord, event_id)
            snapshot = _read_snapshot(record) if record is not None else None
            if (
                record is None
                or snapshot is None
                or snapshot.kind is not SnapshotKind.DELETE
                or snapshot.taken_at < current_time - SNAPSHOT_RETENTION
                or not snapshot.can_restore(current_time)
            ):
                LOGGER.debug(
                    "No deleted event to restore; event_id=%s snapshot=%s",
                    event_id,
                    snapshot.kind.value if snapshot is not None else None,
                )
                return None
            payload = json.loads(record.payload)
            event_record = session.get(EventRecord, event_id)
            if event_record is None:
                event_record = EventRecord(
                    **_known_values(EventRecord, payload["event"])
                )
                session.add(event_record)
            elif event_record.created_at != payload["event"]["created_at"]:
                raise ValueError(f"Event {event_id} is another event now")
            duration = timedelta(minutes=event_record.duration_minutes)
            occurrences: list[EventOccurrenceRecord] = []
            dropped = 0
            signups = 0
            runs = sorted(payload["runs"], key=lambda run: run["start_time"])
            for run in runs:
                if _parse_time(run["start_time"]) + duration <= current_time:
                    dropped += 1
                    continue
                occurrence = EventOccurrenceRecord(
                    event_id=event_id,
                    start_time=run["start_time"],
                    message_id=None,
                    thread_id=None,
                    status=EventStatus.OPEN.value,
                    needs_refresh=True,
                )
                session.add(occurrence)
                # The sign-ups are keyed by the new row, so its id is needed.
                session.flush()
                for values in run["signups"]:
                    session.add(
                        EventSignupRecord(
                            **_known_values(
                                EventSignupRecord,
                                values,
                                occurrence_id=occurrence.occurrence_id,
                            )
                        )
                    )
                for values in run["reminders"]:
                    session.add(
                        EventReminderRecord(
                            **_known_values(
                                EventReminderRecord,
                                values,
                                occurrence_id=occurrence.occurrence_id,
                            )
                        )
                    )
                occurrences.append(occurrence)
                signups += len(run["signups"])
            restored_settings = 0
            for key, record_type in _PER_EVENT_RECORDS:
                for values in payload.get(key, []):
                    if (
                        session.get(
                            record_type,
                            (event_id, values["discord_user_id"]),
                        )
                        is not None
                    ):
                        continue
                    session.add(
                        record_type(**_known_values(record_type, values))
                    )
                    restored_settings += 1
            session.delete(record)
            session.commit()
            LOGGER.debug(
                "Restored a deleted event; event_id=%s runs_restored=%s "
                "runs_dropped=%s signups=%s settings_restored=%s",
                event_id,
                len(occurrences),
                dropped,
                signups,
                restored_settings,
            )
            return RestoredEvent(
                event=_event_from_record(event_record),
                occurrences=tuple(
                    _occurrence_from_record(occurrence)
                    for occurrence in occurrences
                ),
                dropped=dropped,
            )

    def purge_snapshots(self, now: datetime | None = None) -> int:
        """Drop the snapshots too old to restore. Returns how many went."""
        current_time = now if now is not None else datetime.now(UTC)
        expired = EventSnapshotRecord.taken_at < _serialize_time(
            current_time - SNAPSHOT_RETENTION
        )
        with self._sessions() as session:
            purged = session.scalar(
                select(func.count())
                .select_from(EventSnapshotRecord)
                .where(expired)
            )
            if purged:
                session.execute(delete(EventSnapshotRecord).where(expired))
                session.commit()
        if purged:
            LOGGER.debug("Purged expired event snapshots; count=%s", purged)
        return purged or 0

    def has_posted_occurrence(self, event_id: int) -> bool:
        with self._sessions() as session:
            record = session.scalars(
                select(EventOccurrenceRecord.occurrence_id)
                .where(EventOccurrenceRecord.event_id == event_id)
                .where(EventOccurrenceRecord.message_id.is_not(None))
                .limit(1)
            ).first()
            return record is not None

    def has_later_occurrence(self, event_id: int, after: datetime) -> bool:
        with self._sessions() as session:
            records = session.scalars(
                select(EventOccurrenceRecord).where(
                    EventOccurrenceRecord.event_id == event_id
                )
            ).all()
            return any(
                _parse_time(record.start_time) > after for record in records
            )

    def get_signups(self, occurrence_id: int) -> list[EventSignup]:
        with self._sessions() as session:
            records = session.scalars(
                select(EventSignupRecord)
                .where(EventSignupRecord.occurrence_id == occurrence_id)
                # The user id tiebreak keeps FCFS ordering deterministic when
                # two signups share a timestamp; seating priority depends on
                # this order.
                .order_by(
                    EventSignupRecord.signed_up_at,
                    EventSignupRecord.discord_user_id,
                )
            ).all()
            return [_signup_from_record(record) for record in records]

    def get_signup(
        self,
        occurrence_id: int,
        discord_user_id: int,
    ) -> EventSignup | None:
        with self._sessions() as session:
            record = session.get(
                EventSignupRecord,
                (occurrence_id, discord_user_id),
            )
            return _signup_from_record(record) if record is not None else None

    def add_signup(
        self,
        *,
        occurrence_id: int,
        discord_user_id: int,
        role: EventRole | None,
        assigned_role: EventRole | None,
        flex_roles: tuple[EventRole, ...],
        waitlisted: bool,
        now: datetime | None = None,
        fill: bool = False,
    ) -> EventSignup:
        signed_up_at = now if now is not None else datetime.now(UTC)
        with self._sessions() as session:
            existing = session.get(
                EventSignupRecord,
                (occurrence_id, discord_user_id),
            )
            if existing is not None:
                raise ValueError("You are already signed up for this event.")
            record = EventSignupRecord(
                occurrence_id=occurrence_id,
                discord_user_id=discord_user_id,
                role=role.value if role is not None else None,
                assigned_role=(
                    assigned_role.value if assigned_role is not None else None
                ),
                flex_roles=_serialize_roles(flex_roles),
                signed_up_at=_serialize_time(signed_up_at),
                waitlisted=waitlisted,
                fill=fill,
            )
            session.add(record)
            session.commit()
            LOGGER.debug(
                "Added event signup; occurrence_id=%s user_id=%s role=%s "
                "assigned_role=%s flex_count=%s waitlisted=%s fill=%s",
                occurrence_id,
                discord_user_id,
                role.value if role is not None else None,
                assigned_role.value if assigned_role is not None else None,
                len(flex_roles),
                waitlisted,
                fill,
            )
            return _signup_from_record(record)

    def remove_signup(
        self,
        occurrence_id: int,
        discord_user_id: int,
    ) -> EventSignup | None:
        with self._sessions() as session:
            record = session.get(
                EventSignupRecord,
                (occurrence_id, discord_user_id),
            )
            if record is None:
                return None
            removed = _signup_from_record(record)
            session.delete(record)
            # The member may have held the mentee slot, or the seat they free
            # may be about to go to somebody waiting for it; either way the
            # slot is settled against the roster that is left.
            _settle_mentee(session, occurrence_id)
            session.commit()
        LOGGER.debug(
            "Removed event signup; occurrence_id=%s user_id=%s waitlisted=%s",
            occurrence_id,
            discord_user_id,
            removed.waitlisted,
        )
        return removed

    def set_signup_fill(
        self,
        occurrence_id: int,
        discord_user_id: int,
        fill: bool,
        now: datetime | None = None,
    ) -> EventSignup | None:
        """Make a signup a fill, or a normal one, and return it as stored.

        A member who stops being a fill takes their priority among everyone
        else from now, as if they had just signed up: otherwise signing up as
        a fill early would hold a place ahead of members who signed up
        normally since. Returns None when the member is not signed up.
        """
        with self._sessions() as session:
            record = session.get(
                EventSignupRecord,
                (occurrence_id, discord_user_id),
            )
            if record is None:
                return None
            if record.fill != fill:
                record.fill = fill
                if not fill:
                    record.signed_up_at = _serialize_time(
                        now if now is not None else datetime.now(UTC)
                    )
                session.commit()
                LOGGER.debug(
                    "Set signup fill; occurrence_id=%s user_id=%s fill=%s",
                    occurrence_id,
                    discord_user_id,
                    fill,
                )
            return _signup_from_record(record)

    def get_fill_preference(
        self,
        event_id: int,
        discord_user_id: int,
    ) -> bool:
        """Whether the member asked to be a fill for every run of an event."""
        with self._sessions() as session:
            return (
                session.get(
                    EventFillPreferenceRecord,
                    (event_id, discord_user_id),
                )
                is not None
            )

    def set_fill_preference(
        self,
        event_id: int,
        discord_user_id: int,
        fill: bool,
    ) -> None:
        with self._sessions() as session:
            record = session.get(
                EventFillPreferenceRecord,
                (event_id, discord_user_id),
            )
            if not fill:
                if record is not None:
                    session.delete(record)
                    session.commit()
            elif record is None:
                # As for the mentee opt-out: a row written for an event that
                # has since been deleted would apply to the next event that
                # SQLite hands its id to.
                if session.get(EventRecord, event_id) is None:
                    LOGGER.debug(
                        "Skipped a fill preference for a deleted event; "
                        "event_id=%s user_id=%s",
                        event_id,
                        discord_user_id,
                    )
                    return
                session.add(
                    EventFillPreferenceRecord(
                        event_id=event_id,
                        discord_user_id=discord_user_id,
                    )
                )
                session.commit()
        LOGGER.debug(
            "Stored a fill preference; event_id=%s user_id=%s fill=%s",
            event_id,
            discord_user_id,
            fill,
        )

    def set_signup_edit_tokens(
        self,
        occurrence_id: int,
        discord_user_id: int,
        tokens: float,
        now: datetime,
    ) -> None:
        with self._sessions() as session:
            record = session.get(
                EventSignupRecord,
                (occurrence_id, discord_user_id),
            )
            if record is None:
                raise ValueError("You are not signed up for this event.")
            record.edit_tokens = tokens
            record.edit_tokens_updated_at = _serialize_time(now)
            session.commit()
        LOGGER.debug(
            "Set signup edit tokens; occurrence_id=%s user_id=%s tokens=%.2f",
            occurrence_id,
            discord_user_id,
            tokens,
        )

    def update_signup_roles(
        self,
        occurrence_id: int,
        discord_user_id: int,
        *,
        role: EventRole,
        flex_roles: tuple[EventRole, ...],
        assigned_role: EventRole | None,
        waitlisted: bool,
    ) -> None:
        # An "edit my signup" rewrites the member's declared roles in place.
        # signed_up_at is deliberately left untouched: the whole point of
        # editing over sign-out-and-rejoin is keeping the member's original
        # seat and queue priority.
        with self._sessions() as session:
            record = session.get(
                EventSignupRecord,
                (occurrence_id, discord_user_id),
            )
            if record is None:
                raise ValueError("You are not signed up for this event.")
            record.role = role.value
            record.flex_roles = _serialize_roles(flex_roles)
            record.assigned_role = (
                assigned_role.value if assigned_role is not None else None
            )
            record.waitlisted = waitlisted
            # An edit can cost the member their seat, and a mentee without a
            # seat hands the slot on.
            _settle_mentee(session, occurrence_id)
            session.commit()
        LOGGER.debug(
            "Updated event signup roles; occurrence_id=%s user_id=%s "
            "role=%s flex_count=%s assigned_role=%s waitlisted=%s",
            occurrence_id,
            discord_user_id,
            role.value,
            len(flex_roles),
            assigned_role.value if assigned_role is not None else None,
            waitlisted,
        )

    def apply_roster_assignments(
        self,
        occurrence_id: int,
        assignments: Sequence[RosterAssignment],
    ) -> None:
        # One mutation can move several signups at once (a reshuffle to admit
        # a new member, waitlist promotions, a category rebalance), so all
        # rows are written in a single transaction: a missing row raises
        # before the commit and rolls the whole batch back, leaving no
        # half-reshuffled roster behind.
        if not assignments:
            LOGGER.debug(
                "No roster assignments to apply; occurrence_id=%s",
                occurrence_id,
            )
            return
        with self._sessions() as session:
            for assignment in assignments:
                record = session.get(
                    EventSignupRecord,
                    (occurrence_id, assignment.discord_user_id),
                )
                if record is None:
                    raise ValueError(
                        "The signup to reassign no longer exists."
                    )
                record.role = (
                    assignment.role.value
                    if assignment.role is not None
                    else None
                )
                record.assigned_role = (
                    assignment.assigned_role.value
                    if assignment.assigned_role is not None
                    else None
                )
                record.waitlisted = assignment.waitlisted
                if assignment.flex_roles is not None:
                    record.flex_roles = _serialize_roles(
                        assignment.flex_roles
                    )
            # A promotion off the waitlist can seat somebody who is waiting
            # for the mentee slot, and a rebalance can unseat its holder.
            _settle_mentee(session, occurrence_id)
            session.commit()
        LOGGER.debug(
            "Applied roster assignments; occurrence_id=%s changed=%s",
            occurrence_id,
            len(assignments),
        )

    def set_signup_mentee(
        self,
        occurrence_id: int,
        discord_user_id: int,
        requested: bool,
        now: datetime | None = None,
    ) -> EventSignup:
        """Put a member's claim on the mentee slot, or take it back.

        Whether the claim holds the slot or waits for it is not the caller's
        to say: the slot is settled against the whole roster in the same
        transaction, so the row returned carries where the member stands. A
        claim repeated keeps its original time and with it the member's place
        in the queue. Withdrawing hands the slot to whoever is next.
        """
        requested_at = now if now is not None else datetime.now(UTC)
        with self._sessions() as session:
            record = session.get(
                EventSignupRecord,
                (occurrence_id, discord_user_id),
            )
            if record is None:
                raise ValueError("You are not signed up for this event.")
            previous = record.mentee
            if not requested:
                record.mentee = MenteeStatus.NONE.value
                record.mentee_requested_at = None
            elif record.mentee == MenteeStatus.NONE.value:
                # Queued behind everyone until the settle below says
                # otherwise; it is the one place the slot is handed out.
                record.mentee = MenteeStatus.WAITLISTED.value
                record.mentee_requested_at = _serialize_time(requested_at)
            _settle_mentee(session, occurrence_id)
            session.commit()
            signup = _signup_from_record(record)
        LOGGER.debug(
            "Stored a mentee claim; occurrence_id=%s user_id=%s "
            "requested=%s previous=%s status=%s",
            occurrence_id,
            discord_user_id,
            requested,
            previous,
            signup.mentee.value,
        )
        return signup

    def mentee_question_declined(
        self,
        event_id: int,
        discord_user_id: int,
    ) -> bool:
        with self._sessions() as session:
            return (
                session.get(
                    EventMenteeOptOutRecord,
                    (event_id, discord_user_id),
                )
                is not None
            )

    def set_mentee_question_declined(
        self,
        event_id: int,
        discord_user_id: int,
        declined: bool,
    ) -> None:
        with self._sessions() as session:
            record = session.get(
                EventMenteeOptOutRecord,
                (event_id, discord_user_id),
            )
            if not declined:
                if record is not None:
                    session.delete(record)
                    session.commit()
            elif record is None:
                # The question can sit open until it times out, and the event
                # can be deleted meanwhile. SQLite hands a deleted event's id
                # to the next one created, so a row written for the event that
                # has gone would silence the question on an unrelated one.
                if session.get(EventRecord, event_id) is None:
                    LOGGER.debug(
                        "Skipped a mentee opt-out for a deleted event; "
                        "event_id=%s user_id=%s",
                        event_id,
                        discord_user_id,
                    )
                    return
                session.add(
                    EventMenteeOptOutRecord(
                        event_id=event_id,
                        discord_user_id=discord_user_id,
                    )
                )
                session.commit()
        LOGGER.debug(
            "Stored a mentee question answer; event_id=%s user_id=%s "
            "declined=%s",
            event_id,
            discord_user_id,
            declined,
        )

    def get_signup_preference(
        self,
        event_id: int,
        discord_user_id: int,
    ) -> SignupPreference | None:
        with self._sessions() as session:
            record = session.get(
                EventSignupPreferenceRecord,
                (event_id, discord_user_id),
            )
            if record is None:
                return None
            return SignupPreference(
                event_id=record.event_id,
                discord_user_id=record.discord_user_id,
                role=EventRole(record.role) if record.role else None,
                flex_roles=_parse_roles(record.flex_roles),
                mode=PreferenceMode(record.mode),
            )

    def set_signup_preference(
        self,
        event_id: int,
        discord_user_id: int,
        role: EventRole | None,
        flex_roles: tuple[EventRole, ...],
        mode: PreferenceMode,
    ) -> None:
        with self._sessions() as session:
            # A role-memory view can sit open until it times out, and the
            # event can be deleted while it does. SQLite does not enforce the
            # foreign key, and it hands a deleted event's id to the next event
            # created, so a row written for the event that has gone would be
            # inherited by an unrelated one - silently seating a member who
            # was never asked. Re-read the event here and drop the write if it
            # is gone.
            if session.get(EventRecord, event_id) is None:
                LOGGER.debug(
                    "Skipped a signup preference for a deleted event; "
                    "event_id=%s user_id=%s mode=%s",
                    event_id,
                    discord_user_id,
                    mode.value,
                )
                return
            record = session.get(
                EventSignupPreferenceRecord,
                (event_id, discord_user_id),
            )
            if record is None:
                record = EventSignupPreferenceRecord(
                    event_id=event_id,
                    discord_user_id=discord_user_id,
                )
                session.add(record)
            record.role = role.value if role is not None else None
            record.flex_roles = _serialize_roles(flex_roles)
            record.mode = mode.value
            session.commit()
        LOGGER.debug(
            "Stored event signup preference; event_id=%s user_id=%s mode=%s "
            "has_role=%s flex_count=%s",
            event_id,
            discord_user_id,
            mode.value,
            role is not None,
            len(flex_roles),
        )

    def get_auto_signup(
        self,
        event_id: int,
        discord_user_id: int,
    ) -> AutoSignup | None:
        with self._sessions() as session:
            record = session.get(
                EventAutoSignupRecord,
                (event_id, discord_user_id),
            )
            if record is None:
                return None
            return _auto_signup_from_record(record)

    def set_auto_signup(
        self,
        event_id: int,
        discord_user_id: int,
        choice: AutoSignupChoice,
        role: EventRole | None,
        flex_roles: tuple[EventRole, ...],
    ) -> None:
        with self._sessions() as session:
            record = session.get(
                EventAutoSignupRecord,
                (event_id, discord_user_id),
            )
            if record is None:
                record = EventAutoSignupRecord(
                    event_id=event_id,
                    discord_user_id=discord_user_id,
                    choice=choice.value,
                )
                session.add(record)
            record.choice = choice.value
            record.role = role.value if role is not None else None
            record.flex_roles = _serialize_roles(flex_roles)
            session.commit()
        LOGGER.debug(
            "Stored event auto signup choice; event_id=%s user_id=%s "
            "choice=%s",
            event_id,
            discord_user_id,
            choice.value,
        )

    def get_auto_signup_entries(self, event_id: int) -> list[AutoSignup]:
        with self._sessions() as session:
            records = session.scalars(
                select(EventAutoSignupRecord)
                .where(EventAutoSignupRecord.event_id == event_id)
                .where(
                    EventAutoSignupRecord.choice == AutoSignupChoice.YES.value
                )
                .order_by(EventAutoSignupRecord.discord_user_id)
            ).all()
            return [_auto_signup_from_record(record) for record in records]

    def get_member_auto_signups(
        self,
        discord_user_id: int,
    ) -> dict[int, AutoSignup]:
        """One member's switched-on automatic sign-ups, keyed by event id.

        The calendar marks every projected run these will seat the member on,
        across every series, so they are read in one query rather than one
        per event.
        """
        with self._sessions() as session:
            records = session.scalars(
                select(EventAutoSignupRecord)
                .where(
                    EventAutoSignupRecord.discord_user_id == discord_user_id
                )
                .where(
                    EventAutoSignupRecord.choice == AutoSignupChoice.YES.value
                )
            ).all()
            entries = {
                record.event_id: _auto_signup_from_record(record)
                for record in records
            }
        LOGGER.debug(
            "Loaded member auto signups; user_id=%s count=%s",
            discord_user_id,
            len(entries),
        )
        return entries

