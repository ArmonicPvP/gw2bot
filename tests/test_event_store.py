from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from gw2bot.core.database import create_database_engine, initialize_database
from gw2bot.events.models import (
    AutoSignupChoice,
    EventCategory,
    EventRole,
    EventStatus,
    MenteeStatus,
    PreferenceMode,
    RepeatFrequency,
    RosterAssignment,
    SnapshotKind,
)
from gw2bot.events.store import EventStore

START = datetime(2027, 1, 30, 20, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path):
    store = EventStore(str(tmp_path / "gw2bot.db"))
    yield store
    store.close()


def test_migration_adds_delete_previous_on_repeat_to_existing_db(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before the
    # column existed by dropping it and inserting a legacy row.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE gw2_events "
                "DROP COLUMN delete_previous_on_repeat"
            )
        )
        connection.execute(
            text(
                "INSERT INTO gw2_events (category, title, description, "
                "channel_id, leader_discord_id, start_time, duration_minutes, "
                "repeat_frequency, repeat_days, created_at, cancelled, "
                "ping_role_ids) VALUES "
                "('Fractal', 't', 'd', 1, 2, "
                "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                "'2027-01-01T00:00:00+00:00', 0, '')"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "delete_previous_on_repeat" in added
    store = EventStore(db_path)
    try:
        legacy = store.get_event(1)
        assert legacy is not None
        # The backfilled column defaults to False for pre-existing rows.
        assert legacy.delete_previous_on_repeat is False
    finally:
        store.close()


def test_migration_adds_ping_role_ids_to_existing_db(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before events
    # could ping roles by dropping the column and inserting a legacy row.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE gw2_events DROP COLUMN ping_role_ids")
        )
        connection.execute(
            text(
                "INSERT INTO gw2_events (category, title, description, "
                "channel_id, leader_discord_id, start_time, duration_minutes, "
                "repeat_frequency, repeat_days, created_at, cancelled, "
                "delete_previous_on_repeat) VALUES "
                "('Fractal', 't', 'd', 1, 2, "
                "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                "'2027-01-01T00:00:00+00:00', 0, 0)"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "ping_role_ids" in added
    store = EventStore(db_path)
    try:
        legacy = store.get_event(1)
        assert legacy is not None
        # An event created before the feature existed pings nobody.
        assert legacy.ping_role_ids == ()
    finally:
        store.close()


def test_migration_adds_requirements_to_existing_db(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before events
    # carried requirements by dropping the column and inserting a legacy row.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE gw2_events DROP COLUMN requirements")
        )
        connection.execute(
            text(
                "INSERT INTO gw2_events (category, title, description, "
                "channel_id, leader_discord_id, start_time, duration_minutes, "
                "repeat_frequency, repeat_days, created_at, cancelled, "
                "delete_previous_on_repeat, ping_role_ids) VALUES "
                "('Fractal', 't', 'd', 1, 2, "
                "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                "'2027-01-01T00:00:00+00:00', 0, 0, '')"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "requirements" in added
    store = EventStore(db_path)
    try:
        legacy = store.get_event(1)
        assert legacy is not None
        # An event created before the feature existed has no requirements.
        assert legacy.requirements == ""
    finally:
        store.close()


def test_migration_adds_repeat_until_to_existing_db(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before a
    # series could end by dropping the column and inserting a legacy row.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE gw2_events DROP COLUMN repeat_until")
        )
        connection.execute(
            text(
                "INSERT INTO gw2_events (category, title, description, "
                "channel_id, leader_discord_id, start_time, duration_minutes, "
                "repeat_frequency, repeat_days, created_at, cancelled, "
                "delete_previous_on_repeat, ping_role_ids, requirements) "
                "VALUES ('Fractal', 't', 'd', 1, 2, "
                "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                "'2027-01-01T00:00:00+00:00', 0, 0, '', '')"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "repeat_until" in added
    store = EventStore(db_path)
    try:
        legacy = store.get_event(1)
        assert legacy is not None
        # A series created before the feature existed repeats forever.
        assert legacy.repeat_until is None
    finally:
        store.close()


def test_migration_adds_edit_token_columns_to_existing_db(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before the
    # edit rate limit existed by dropping its columns and inserting a legacy
    # signup row.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE gw2_event_signups DROP COLUMN edit_tokens")
        )
        connection.execute(
            text(
                "ALTER TABLE gw2_event_signups "
                "DROP COLUMN edit_tokens_updated_at"
            )
        )
        connection.execute(
            text(
                "INSERT INTO gw2_event_signups (occurrence_id, "
                "discord_user_id, role, assigned_role, flex_roles, "
                "signed_up_at, waitlisted) VALUES "
                "(1, 2, 'Just DPS', 'Just DPS', '', "
                "'2027-01-01T00:00:00+00:00', 0)"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "edit_tokens" in added
    assert "edit_tokens_updated_at" in added
    store = EventStore(db_path)
    try:
        legacy = store.get_signup(1, 2)
        assert legacy is not None
        # Pre-existing signups start with a full, never-spent bucket.
        assert legacy.edit_tokens == 3.0
        assert legacy.edit_tokens_updated_at is None
    finally:
        store.close()


def test_migration_backfills_occurrence_channel_id(tmp_path: Path) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before the
    # occurrence tracked its own channel.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE gw2_event_occurrences DROP COLUMN channel_id")
        )
        connection.execute(
            text(
                "INSERT INTO gw2_events (category, title, description, "
                "channel_id, leader_discord_id, start_time, duration_minutes, "
                "repeat_frequency, repeat_days, created_at, cancelled, "
                "delete_previous_on_repeat, ping_role_ids) VALUES "
                "('Fractal', 't', 'd', 4321, 2, "
                "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                "'2027-01-01T00:00:00+00:00', 0, 0, '')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO gw2_event_occurrences (event_id, start_time, "
                "message_id, thread_id, status, needs_refresh, "
                "ping_role_ids, stale_ping_messages) VALUES "
                "(1, '2027-01-30T20:00:00+00:00', 555, 777, 'over', 0, '', '')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO gw2_event_occurrences (event_id, start_time, "
                "message_id, thread_id, status, needs_refresh, "
                "ping_role_ids, stale_ping_messages) VALUES "
                "(1, '2027-01-31T20:00:00+00:00', NULL, NULL, 'open', 0, '', "
                "'')"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "channel_id" in added
    store = EventStore(db_path)
    try:
        posted, unposted = store.get_event_occurrences(1)
        # A legacy posted row is backfilled from the event's channel, which is
        # the only channel it could have been posted through.
        assert posted.channel_id == 4321
        # An unposted row has no message, so it has no channel either.
        assert unposted.channel_id is None
    finally:
        store.close()


def test_migration_adds_the_announcement_columns(tmp_path: Path) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before an
    # event could ping its roles from a channel of its own.
    initialize_database(engine)
    with engine.begin() as connection:
        for column in (
            "ping_channel_id",
            "ping_message_id",
            "ping_role_ids",
            "stale_ping_messages",
        ):
            connection.execute(
                text(
                    "ALTER TABLE gw2_event_occurrences DROP COLUMN "
                    f"{column}"
                )
            )
        connection.execute(
            text(
                "INSERT INTO gw2_events (category, title, description, "
                "channel_id, leader_discord_id, start_time, duration_minutes, "
                "repeat_frequency, repeat_days, created_at, cancelled, "
                "delete_previous_on_repeat, ping_role_ids) VALUES "
                "('Fractal', 't', 'd', 4321, 2, "
                "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                "'2027-01-01T00:00:00+00:00', 0, 0, '11')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO gw2_event_occurrences (event_id, start_time, "
                "channel_id, message_id, thread_id, status, needs_refresh) "
                "VALUES (1, '2027-01-30T20:00:00+00:00', 4321, 555, 777, "
                "'open', 0)"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "ping_channel_id" in added
    assert "stale_ping_messages" in added
    store = EventStore(db_path)
    try:
        (occurrence,) = store.get_event_occurrences(1)
        # Nothing to backfill: no release before this one sent an
        # announcement, so a legacy row correctly reads as having none - and
        # none left over to remove either.
        assert occurrence.ping_channel_id is None
        assert occurrence.ping_message_id is None
        assert occurrence.ping_role_ids == ()
        assert occurrence.stale_ping_messages == ()
    finally:
        store.close()


def test_migration_scopes_legacy_signup_preferences_to_events(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created while
    # remembered roles were a single global row per member.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE gw2_event_signup_preferences"))
        connection.execute(
            text(
                "CREATE TABLE gw2_event_signup_preferences ("
                "discord_user_id INTEGER NOT NULL PRIMARY KEY, "
                "role VARCHAR, flex_roles VARCHAR NOT NULL, "
                "mode VARCHAR NOT NULL)"
            )
        )
        for title in ("Signed up", "Never joined"):
            connection.execute(
                text(
                    "INSERT INTO gw2_events (category, title, description, "
                    "channel_id, leader_discord_id, start_time, "
                    "duration_minutes, repeat_frequency, repeat_days, "
                    "created_at, cancelled, delete_previous_on_repeat, "
                    "ping_role_ids) VALUES "
                    f"('Fractal', '{title}', 'd', 1, 2, "
                    "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                    "'2027-01-01T00:00:00+00:00', 0, 0, '')"
                )
            )
        # Two occurrences of the first event, so the fan-out must not write a
        # duplicate row for the member seated in both.
        for start in ("2027-01-30T20:00:00+00:00", "2027-01-31T20:00:00+00:00"):
            connection.execute(
                text(
                    "INSERT INTO gw2_event_occurrences (event_id, start_time, "
                    "channel_id, message_id, thread_id, status, "
                    "needs_refresh, ping_role_ids, stale_ping_messages) VALUES "
                    f"(1, '{start}', 1, NULL, NULL, 'open', 0, '', '')"
                )
            )
        for occurrence_id in (1, 2):
            connection.execute(
                text(
                    "INSERT INTO gw2_event_signups (occurrence_id, "
                    "discord_user_id, role, assigned_role, flex_roles, "
                    "signed_up_at, waitlisted, edit_tokens, "
                    "edit_tokens_updated_at) VALUES "
                    f"({occurrence_id}, 42, 'Alacrity Heal', "
                    "'Alacrity Heal', 'Just DPS', "
                    "'2027-01-01T00:00:00+00:00', 0, 3.0, NULL)"
                )
            )
        connection.execute(
            text(
                "INSERT INTO gw2_event_signup_preferences (discord_user_id, "
                "role, flex_roles, mode) VALUES "
                "(42, 'Alacrity Heal', 'Just DPS', 'remember'), "
                "(7, NULL, '', 'never_ask')"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "signup_preference_event_id" in added
    store = EventStore(db_path)
    try:
        # The member kept their memory for the event they had signed up for.
        remembered = store.get_signup_preference(1, 42)
        assert remembered is not None
        assert remembered.role is EventRole.ALACRITY_HEAL
        assert remembered.flex_roles == (EventRole.DPS,)
        assert remembered.mode is PreferenceMode.REMEMBER
        # An event they never joined starts fresh, so their first signup for
        # it asks for roles.
        assert store.get_signup_preference(2, 42) is None
        # A legacy row for someone with no signups at all has no event to
        # belong to and is dropped.
        assert store.get_signup_preference(1, 7) is None
    finally:
        store.close()


def test_migration_adds_the_mentee_columns_to_existing_db(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before events
    # offered a mentee slot by dropping its columns and inserting legacy rows.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE gw2_events DROP COLUMN mentee_enabled")
        )
        for column in ("mentee", "mentee_requested_at"):
            connection.execute(
                text(f"ALTER TABLE gw2_event_signups DROP COLUMN {column}")
            )
        connection.execute(
            text(
                "INSERT INTO gw2_events (category, title, description, "
                "channel_id, leader_discord_id, start_time, duration_minutes, "
                "repeat_frequency, repeat_days, created_at, cancelled, "
                "delete_previous_on_repeat, ping_role_ids, requirements) "
                "VALUES ('Fractal', 't', 'd', 1, 2, "
                "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                "'2027-01-01T00:00:00+00:00', 0, 0, '', '')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO gw2_event_signups (occurrence_id, "
                "discord_user_id, role, assigned_role, flex_roles, "
                "signed_up_at, waitlisted, edit_tokens) VALUES "
                "(1, 2, 'Just DPS', 'Just DPS', '', "
                "'2027-01-01T00:00:00+00:00', 0, 3.0)"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert {"mentee_enabled", "mentee", "mentee_requested_at"} <= added
    store = EventStore(db_path)
    try:
        legacy = store.get_event(1)
        assert legacy is not None
        # An event created before the slot existed never offered one, and no
        # signup made before it could have asked for it.
        assert legacy.mentee_enabled is False
        signup = store.get_signup(1, 2)
        assert signup is not None
        assert signup.mentee is MenteeStatus.NONE
        assert signup.mentee_requested_at is None
    finally:
        store.close()


def test_migration_adds_the_fill_column_to_existing_db(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before
    # members could sign up as a fill.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE gw2_event_signups DROP COLUMN fill")
        )
        connection.execute(
            text(
                "INSERT INTO gw2_events (category, title, description, "
                "channel_id, leader_discord_id, start_time, duration_minutes, "
                "repeat_frequency, repeat_days, created_at, cancelled, "
                "delete_previous_on_repeat, ping_role_ids, requirements) "
                "VALUES ('Fractal', 't', 'd', 1, 2, "
                "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                "'2027-01-01T00:00:00+00:00', 0, 0, '', '')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO gw2_event_signups (occurrence_id, "
                "discord_user_id, role, assigned_role, flex_roles, "
                "signed_up_at, waitlisted, edit_tokens) VALUES "
                "(1, 2, 'Just DPS', 'Just DPS', '', "
                "'2027-01-01T00:00:00+00:00', 0, 3.0)"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "fill" in added
    store = EventStore(db_path)
    try:
        # Every signup made before fills existed was a normal one.
        signup = store.get_signup(1, 2)
        assert signup is not None
        assert signup.fill is False
    finally:
        store.close()


def test_migration_adds_max_participants_to_existing_db(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "legacy.db")
    engine = create_database_engine(db_path)
    # Build the current schema, then simulate a database created before a
    # headcount event could carry its own cap by dropping the column.
    initialize_database(engine)
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE gw2_events DROP COLUMN max_participants")
        )
        connection.execute(
            text(
                "INSERT INTO gw2_events (category, title, description, "
                "channel_id, leader_discord_id, start_time, duration_minutes, "
                "repeat_frequency, repeat_days, created_at, cancelled, "
                "delete_previous_on_repeat, ping_role_ids, requirements, "
                "mentee_enabled) VALUES ('Open World', 't', 'd', 1, 2, "
                "'2027-01-30T20:00:00+00:00', 90, 'daily', '', "
                "'2027-01-01T00:00:00+00:00', 0, 0, '', '', 0)"
            )
        )

    added = initialize_database(engine)
    engine.dispose()

    assert "max_participants" in added
    store = EventStore(db_path)
    try:
        legacy = store.get_event(1)
        assert legacy is not None
        # An event created before the cap existed seats its category's own
        # squad size.
        assert legacy.max_participants is None
        assert legacy.capacity.total == 50
    finally:
        store.close()


def create_event(store: EventStore, **overrides: object):
    parameters: dict = {
        "category": EventCategory.FRACTAL,
        "title": "Kitty Cleanup",
        "description": "Bring food.",
        "channel_id": 1234,
        "leader_discord_id": 42,
        "start_time": START,
        "duration_minutes": 90,
        "repeat_frequency": RepeatFrequency.NONE,
        "repeat_days": (),
    }
    parameters.update(overrides)
    return store.create_event(**parameters)


class TestEventStoreEvents:
    def test_create_and_get_event_round_trip(self, store: EventStore) -> None:
        created = create_event(
            store,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(2, 6),
        )

        loaded = store.get_event(created.event_id)

        assert loaded == created
        assert loaded is not None
        assert loaded.category is EventCategory.FRACTAL
        assert loaded.start_time == START
        assert loaded.repeat_frequency is RepeatFrequency.WEEKLY
        assert loaded.repeat_days == (2, 6)
        assert not loaded.cancelled

    def test_get_event_returns_none_for_unknown_id(
        self,
        store: EventStore,
    ) -> None:
        assert store.get_event(999) is None

    def test_update_event_overwrites_fields_and_returns(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        new_start = datetime(2027, 2, 1, 18, 30, tzinfo=UTC)

        updated = store.update_event(
            event_id=event.event_id,
            category=EventCategory.RAID,
            title="New Title",
            description="New description.",
            channel_id=9999,
            leader_discord_id=7,
            start_time=new_start,
            duration_minutes=120,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(0, 3),
        )

        assert updated.category is EventCategory.RAID
        assert updated.title == "New Title"
        assert updated.description == "New description."
        assert updated.channel_id == 9999
        assert updated.leader_discord_id == 7
        assert updated.start_time == new_start
        assert updated.duration_minutes == 120
        assert updated.repeat_frequency is RepeatFrequency.WEEKLY
        assert updated.repeat_days == (0, 3)
        assert store.get_event(event.event_id) == updated

    def test_create_event_stores_delete_previous_on_repeat(
        self,
        store: EventStore,
    ) -> None:
        created = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            delete_previous_on_repeat=True,
        )

        loaded = store.get_event(created.event_id)

        assert loaded is not None
        assert loaded.delete_previous_on_repeat is True

    def test_update_event_sets_delete_previous_on_repeat(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        assert not event.delete_previous_on_repeat

        updated = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_days=(),
            delete_previous_on_repeat=True,
        )

        assert updated.delete_previous_on_repeat is True
        reloaded = store.get_event(event.event_id)
        assert reloaded is not None
        assert reloaded.delete_previous_on_repeat is True

    def test_create_event_round_trips_the_ping_roles_in_order(
        self,
        store: EventStore,
    ) -> None:
        created = create_event(store, ping_role_ids=(31, 12, 25))

        loaded = store.get_event(created.event_id)

        assert loaded is not None
        # The order the commander picked them in is the order they are pinged.
        assert loaded.ping_role_ids == (31, 12, 25)

    def test_an_event_pings_nothing_by_default(
        self,
        store: EventStore,
    ) -> None:
        created = create_event(store)

        loaded = store.get_event(created.event_id)

        assert loaded is not None
        assert loaded.ping_role_ids == ()

    def test_update_event_replaces_the_ping_roles(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, ping_role_ids=(31, 12))

        updated = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
            ping_role_ids=(99,),
        )

        assert updated.ping_role_ids == (99,)
        reloaded = store.get_event(event.event_id)
        assert reloaded is not None
        assert reloaded.ping_role_ids == (99,)

    def test_update_event_can_clear_the_ping_roles(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, ping_role_ids=(31,))

        updated = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        assert updated.ping_role_ids == ()

    def test_create_event_round_trips_the_requirements(
        self,
        store: EventStore,
    ) -> None:
        created = create_event(store, requirements="Level 80")

        loaded = store.get_event(created.event_id)

        assert loaded is not None
        assert loaded.requirements == "Level 80"

    def test_an_event_has_no_requirements_by_default(
        self,
        store: EventStore,
    ) -> None:
        created = create_event(store)

        loaded = store.get_event(created.event_id)

        assert loaded is not None
        assert loaded.requirements == ""

    def test_update_event_replaces_the_requirements(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, requirements="Level 80")

        updated = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
            requirements="Exotic gear",
        )

        assert updated.requirements == "Exotic gear"
        reloaded = store.get_event(event.event_id)
        assert reloaded is not None
        assert reloaded.requirements == "Exotic gear"

    def test_create_event_round_trips_the_series_end(
        self,
        store: EventStore,
    ) -> None:
        end = START + timedelta(days=14)
        created = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_until=end,
        )

        loaded = store.get_event(created.event_id)

        assert loaded is not None
        assert loaded.repeat_until == end
        assert loaded.repeat_until is not None
        assert loaded.repeat_until.tzinfo == UTC

    def test_a_series_has_no_end_by_default(self, store: EventStore) -> None:
        created = create_event(store, repeat_frequency=RepeatFrequency.DAILY)

        loaded = store.get_event(created.event_id)

        assert loaded is not None
        assert loaded.repeat_until is None

    def test_update_event_moves_and_clears_the_series_end(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_until=START + timedelta(days=14),
        )
        common: dict = {
            "event_id": event.event_id,
            "category": event.category,
            "title": event.title,
            "description": event.description,
            "channel_id": event.channel_id,
            "leader_discord_id": event.leader_discord_id,
            "start_time": event.start_time,
            "duration_minutes": event.duration_minutes,
            "repeat_frequency": event.repeat_frequency,
            "repeat_days": event.repeat_days,
        }

        moved = store.update_event(
            **common,
            repeat_until=START + timedelta(days=7),
        )
        cleared = store.update_event(**common)

        assert moved.repeat_until == START + timedelta(days=7)
        assert cleared.repeat_until is None
        reloaded = store.get_event(event.event_id)
        assert reloaded is not None
        assert reloaded.repeat_until is None

    def test_update_event_unknown_id_raises(self, store: EventStore) -> None:
        with pytest.raises(ValueError, match="Unknown event"):
            store.update_event(
                event_id=999,
                category=EventCategory.RAID,
                title="x",
                description="y",
                channel_id=1,
                leader_discord_id=1,
                start_time=START,
                duration_minutes=60,
                repeat_frequency=RepeatFrequency.NONE,
                repeat_days=(),
            )


class TestEventStoreOccurrences:
    def test_create_occurrence_and_store_message(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)

        occurrence = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.set_occurrence_status(
            occurrence.occurrence_id,
            EventStatus.FULL,
        )

        loaded = store.get_occurrence(occurrence.occurrence_id)
        assert loaded is not None
        assert loaded.message_id == 555
        assert loaded.thread_id == 777
        assert loaded.status is EventStatus.FULL

    def test_leftover_announcements_accumulate_and_clear_one_by_one(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)

        store.add_occurrence_stale_ping_message(
            occurrence.occurrence_id, 4321, 9090
        )
        store.add_occurrence_stale_ping_message(
            occurrence.occurrence_id, 4321, 9091
        )
        # A move that keeps the same announcement twice is not owed it twice.
        store.add_occurrence_stale_ping_message(
            occurrence.occurrence_id, 4321, 9090
        )

        loaded = store.get_occurrence(occurrence.occurrence_id)
        assert loaded is not None
        assert loaded.stale_ping_messages == ((4321, 9090), (4321, 9091))

        store.remove_occurrence_stale_ping_message(
            occurrence.occurrence_id, 4321, 9090
        )

        # Only the one removed is forgotten; the other is still owed.
        remaining = store.get_occurrence(occurrence.occurrence_id)
        assert remaining is not None
        assert remaining.stale_ping_messages == ((4321, 9091),)

    def test_posting_a_replacement_leaves_the_leftovers_alone(
        self,
        store: EventStore,
    ) -> None:
        # The message write claims the announcement pair for the new post; a
        # removal still owed has nothing to do with the post going up.
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        store.add_occurrence_stale_ping_message(
            occurrence.occurrence_id, 4321, 9090
        )

        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, None)

        loaded = store.get_occurrence(occurrence.occurrence_id)
        assert loaded is not None
        assert loaded.stale_ping_messages == ((4321, 9090),)

    def test_posted_unfinished_occurrences_excludes_unposted_and_over(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        unposted = store.create_occurrence(event.event_id, START)
        posted = store.create_occurrence(event.event_id, START)
        finished = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(posted.occurrence_id, 1234, 1, None)
        store.set_occurrence_message(finished.occurrence_id, 1234, 2, None)
        store.set_occurrence_status(finished.occurrence_id, EventStatus.OVER)

        live = store.get_posted_unfinished_occurrences()

        assert [entry.occurrence_id for entry in live] == [
            posted.occurrence_id
        ]
        assert unposted.occurrence_id not in {
            entry.occurrence_id for entry in live
        }

    def test_unposted_occurrences_lists_rows_without_a_message(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        unposted = store.create_occurrence(event.event_id, START)
        posted = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(posted.occurrence_id, 1234, 1, None)

        pending = store.get_unposted_occurrences()

        assert [entry.occurrence_id for entry in pending] == [
            unposted.occurrence_id
        ]

    def test_has_posted_occurrence(self, store: EventStore) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)

        assert not store.has_posted_occurrence(event.event_id)

        store.set_occurrence_message(occurrence.occurrence_id, 1234, 1, None)

        assert store.has_posted_occurrence(event.event_id)

    def test_delete_event_removes_occurrences_and_signups(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        store.set_auto_signup(
            event.event_id,
            1,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        untouched = create_event(store)
        untouched_occurrence = store.create_occurrence(
            untouched.event_id,
            START,
        )

        store.delete_event(event.event_id)

        assert store.get_event(event.event_id) is None
        assert store.get_occurrence(occurrence.occurrence_id) is None
        assert store.get_signups(occurrence.occurrence_id) == []
        assert store.get_auto_signup(event.event_id, 1) is None
        assert store.get_event(untouched.event_id) is not None
        assert (
            store.get_occurrence(untouched_occurrence.occurrence_id)
            is not None
        )

    def test_retire_event_removes_only_the_listed_occurrences(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.WEEKLY)
        finished = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(finished.occurrence_id, 1234, 555, 777)
        store.set_occurrence_status(finished.occurrence_id, EventStatus.OVER)
        store.add_signup(
            occurrence_id=finished.occurrence_id,
            discord_user_id=1,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        upcoming = store.create_occurrence(
            event.event_id,
            START.replace(day=6, month=2),
        )
        store.add_signup(
            occurrence_id=upcoming.occurrence_id,
            discord_user_id=2,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        store.mark_reminders_handled(upcoming.occurrence_id, [60])

        store.retire_event(event.event_id, [upcoming.occurrence_id])

        # The event survives with the run it already put on, because the
        # calendar reads an occurrence through its event.
        assert store.get_event(event.event_id) is not None
        assert store.get_occurrence(finished.occurrence_id) is not None
        assert [
            signup.discord_user_id
            for signup in store.get_signups(finished.occurrence_id)
        ] == [1]
        assert store.get_occurrence(upcoming.occurrence_id) is None
        assert store.get_signups(upcoming.occurrence_id) == []
        assert store.get_handled_reminder_offsets(upcoming.occurrence_id) == (
            set()
        )

    def test_marking_posted_occurrences_skips_what_no_pass_refreshes(
        self,
        store: EventStore,
    ) -> None:
        # A change to what the embed renders - the field linking the calendar
        # - reaches a posted message through the refresh flag, because the
        # maintenance pass skips an occurrence whose status has not moved.
        event = create_event(store, repeat_frequency=RepeatFrequency.WEEKLY)
        posted = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(posted.occurrence_id, 1234, 555, 777)
        finished = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(finished.occurrence_id, 1234, 556, 778)
        store.set_occurrence_status(finished.occurrence_id, EventStatus.OVER)
        unposted = store.create_occurrence(event.event_id, START)

        marked = store.mark_posted_occurrences_for_refresh()

        # Only the live post is flagged: a finished run is never refreshed
        # again, and one still to be posted renders its link when it is.
        assert marked == 1
        flagged = store.get_occurrence(posted.occurrence_id)
        assert flagged is not None
        assert flagged.needs_refresh
        for untouched_id in (finished.occurrence_id, unposted.occurrence_id):
            untouched = store.get_occurrence(untouched_id)
            assert untouched is not None
            assert not untouched.needs_refresh

    def test_posts_from_before_the_current_layout_are_rerendered_once(
        self,
        tmp_path: Path,
    ) -> None:
        # The upgrade case: posts already up when the Requirements section
        # was added only show it once something re-renders them, so the first
        # start on the new layout flags them, and later restarts do not.
        db_path = str(tmp_path / "gw2bot.db")
        store = EventStore(db_path)
        try:
            event = create_event(store)
            posted = store.create_occurrence(event.event_id, START)
            store.set_occurrence_message(posted.occurrence_id, 1234, 555, 777)

            assert store.reconcile_posted_render_revision() == 1
            flagged = store.get_occurrence(posted.occurrence_id)
            assert flagged is not None
            assert flagged.needs_refresh
            store.set_occurrence_needs_refresh(posted.occurrence_id, False)
        finally:
            store.close()

        restarted = EventStore(db_path)
        try:
            assert restarted.reconcile_posted_render_revision() == 0
            unflagged = restarted.get_occurrence(posted.occurrence_id)
            assert unflagged is not None
            assert not unflagged.needs_refresh
        finally:
            restarted.close()

    def test_the_render_revision_leaves_unposted_and_finished_runs(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        unposted = store.create_occurrence(event.event_id, START)
        finished = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )
        store.set_occurrence_message(finished.occurrence_id, 1234, 556, 778)
        store.set_occurrence_status(finished.occurrence_id, EventStatus.OVER)

        assert store.reconcile_posted_render_revision() == 0
        for occurrence in (unposted, finished):
            current = store.get_occurrence(occurrence.occurrence_id)
            assert current is not None
            assert not current.needs_refresh

    def test_reconciling_the_same_calendar_twice_reflags_nothing(
        self,
        store: EventStore,
    ) -> None:
        # Re-editing every live message on an ordinary restart costs a Discord
        # call each and changes nothing a member can see.
        event = create_event(store)
        posted = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(posted.occurrence_id, 1234, 555, 777)

        assert store.reconcile_posted_footers("gw2bot.test/calendar") == 1
        store.set_occurrence_needs_refresh(posted.occurrence_id, False)

        assert store.reconcile_posted_footers("gw2bot.test/calendar") == 0
        unflagged = store.get_occurrence(posted.occurrence_id)
        assert unflagged is not None
        assert not unflagged.needs_refresh

    def test_a_database_that_never_named_a_calendar_reflags_on_the_first(
        self,
        store: EventStore,
    ) -> None:
        # The upgrade case: footers rendered before the link existed named no
        # calendar, which is what a database with no stored address means.
        event = create_event(store)
        posted = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(posted.occurrence_id, 1234, 555, 777)

        assert store.reconcile_posted_footers(None) == 0
        assert store.reconcile_posted_footers("gw2bot.test/calendar") == 1

        flagged = store.get_occurrence(posted.occurrence_id)
        assert flagged is not None
        assert flagged.needs_refresh

    def test_reconciling_survives_the_store_being_reopened(
        self,
        tmp_path: Path,
    ) -> None:
        # WEB_ENABLED is bootstrap-only, so the calendar going away is a
        # restart: the address the posts were rendered with has to outlive the
        # process that rendered them, and losing it either way is wrong.
        db_path = str(tmp_path / "gw2bot.db")
        store = EventStore(db_path)
        try:
            event = create_event(store)
            posted = store.create_occurrence(event.event_id, START)
            store.set_occurrence_message(posted.occurrence_id, 1234, 555, 777)
            store.reconcile_posted_footers("gw2bot.test/calendar")
            store.set_occurrence_needs_refresh(posted.occurrence_id, False)
        finally:
            store.close()

        restarted = EventStore(db_path)
        try:
            # Same calendar across the restart: nothing to re-render.
            assert restarted.reconcile_posted_footers(
                "gw2bot.test/calendar"
            ) == 0
            unflagged = restarted.get_occurrence(posted.occurrence_id)
            assert unflagged is not None
            assert not unflagged.needs_refresh

            # Switched off while the bot was down, which no settings change
            # reports: the posts still name it, so they are flagged now.
            assert restarted.reconcile_posted_footers(None) == 1
            flagged = restarted.get_occurrence(posted.occurrence_id)
            assert flagged is not None
            assert flagged.needs_refresh
        finally:
            restarted.close()

    def test_retire_event_ends_the_runs_it_keeps(
        self,
        store: EventStore,
    ) -> None:
        # A run whose refresh kept failing is still reading as open when the
        # event is deleted. Left that way, the next maintenance pass would
        # take it through OVER and seed a successor for a deleted series.
        event = create_event(store, repeat_frequency=RepeatFrequency.WEEKLY)
        stale = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(stale.occurrence_id, 1234, 555, 777)
        store.set_occurrence_needs_refresh(stale.occurrence_id, True)

        store.retire_event(event.event_id, [])

        retired = store.get_occurrence(stale.occurrence_id)
        assert retired is not None
        assert retired.status is EventStatus.OVER
        assert not retired.needs_refresh
        assert store.get_posted_unfinished_occurrences() == []
        assert store.get_active_events() == []

    def test_retire_event_drops_its_auto_signups_and_memories(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.WEEKLY)
        finished = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(finished.occurrence_id, 1234, 555, 777)
        store.set_occurrence_status(finished.occurrence_id, EventStatus.OVER)
        store.set_auto_signup(
            event.event_id,
            1,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        store.set_signup_preference(
            event.event_id,
            1,
            EventRole.DPS,
            (),
            PreferenceMode.REMEMBER,
        )

        store.retire_event(event.event_id, [])

        # Both only ever feed a run still to come, and there is none left.
        assert store.get_auto_signup(event.event_id, 1) is None
        assert store.get_signup_preference(event.event_id, 1) is None

    def test_retire_event_leaves_other_events_alone(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        finished = store.create_occurrence(event.event_id, START)
        store.set_occurrence_status(finished.occurrence_id, EventStatus.OVER)
        untouched = create_event(store, title="Untouched")
        untouched_occurrence = store.create_occurrence(
            untouched.event_id,
            START,
        )
        store.set_auto_signup(
            untouched.event_id,
            1,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        store.retire_event(event.event_id, [])

        kept = store.get_occurrence(untouched_occurrence.occurrence_id)
        assert kept is not None
        assert kept.status is EventStatus.OPEN
        assert store.get_auto_signup(untouched.event_id, 1) is not None

    def test_delete_occurrence_removes_occurrence_and_signups(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        other = store.create_occurrence(event.event_id, START.replace(hour=22))
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )

        store.delete_occurrence(occurrence.occurrence_id)

        assert store.get_occurrence(occurrence.occurrence_id) is None
        assert store.get_signups(occurrence.occurrence_id) == []
        # The event and the other occurrence are untouched.
        assert store.get_event(event.event_id) is not None
        assert store.get_occurrence(other.occurrence_id) is not None

    def test_has_later_occurrence(self, store: EventStore) -> None:
        event = create_event(store)
        store.create_occurrence(event.event_id, START)

        assert not store.has_later_occurrence(event.event_id, START)

        later = START.replace(hour=22)
        store.create_occurrence(event.event_id, later)

        assert store.has_later_occurrence(event.event_id, START)

    def test_set_occurrence_start_time_reschedules(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        new_start = START.replace(hour=22)

        store.set_occurrence_start_time(occurrence.occurrence_id, new_start)

        loaded = store.get_occurrence(occurrence.occurrence_id)
        assert loaded is not None
        assert loaded.start_time == new_start

    def test_set_occurrence_start_time_unknown_raises(
        self,
        store: EventStore,
    ) -> None:
        with pytest.raises(ValueError, match="Unknown event occurrence"):
            store.set_occurrence_start_time(999, START)

    def test_get_event_occurrences_orders_by_start(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        later = store.create_occurrence(
            event.event_id,
            START.replace(hour=23),
        )
        earlier = store.create_occurrence(
            event.event_id,
            START.replace(hour=18),
        )

        occurrences = store.get_event_occurrences(event.event_id)

        assert [entry.occurrence_id for entry in occurrences] == [
            earlier.occurrence_id,
            later.occurrence_id,
        ]

    def test_get_active_events_excludes_over_and_empty_events(
        self,
        store: EventStore,
    ) -> None:
        active = create_event(store, title="Active")
        active_occurrence = store.create_occurrence(active.event_id, START)
        store.set_occurrence_message(
            active_occurrence.occurrence_id, 1234, 1, None
        )
        completed = create_event(store, title="Completed")
        completed_occurrence = store.create_occurrence(
            completed.event_id,
            START,
        )
        store.set_occurrence_status(
            completed_occurrence.occurrence_id,
            EventStatus.OVER,
        )
        create_event(store, title="No occurrences")

        events = store.get_active_events()

        ids = [entry.event_id for entry in events]
        assert active.event_id in ids
        assert completed.event_id not in ids
        assert len(ids) == 1

    def test_get_active_events_orders_newest_first(
        self,
        store: EventStore,
    ) -> None:
        first = create_event(store)
        store.create_occurrence(first.event_id, START)
        second = create_event(store)
        store.create_occurrence(second.event_id, START)

        events = store.get_active_events()

        assert [entry.event_id for entry in events] == [
            second.event_id,
            first.event_id,
        ]

    def test_get_active_events_includes_events_with_mixed_statuses(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        over = store.create_occurrence(event.event_id, START)
        store.set_occurrence_status(over.occurrence_id, EventStatus.OVER)
        store.create_occurrence(event.event_id, START.replace(hour=22))

        events = store.get_active_events()

        # The correlated EXISTS must count the still-live occurrence even when
        # an earlier one is OVER.
        assert event.event_id in [entry.event_id for entry in events]


class TestEventStoreSignups:
    def test_signup_round_trip_orders_by_signup_time(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        first_time = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=2,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(EventRole.QUICKNESS_DPS, EventRole.ALACRITY_DPS),
            waitlisted=False,
            now=first_time.replace(hour=12),
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(),
            waitlisted=False,
            now=first_time,
        )

        signups = store.get_signups(occurrence.occurrence_id)

        assert [signup.discord_user_id for signup in signups] == [1, 2]
        assert signups[1].flex_roles == (
            EventRole.QUICKNESS_DPS,
            EventRole.ALACRITY_DPS,
        )
        loaded = store.get_signup(occurrence.occurrence_id, 1)
        assert loaded is not None
        assert loaded.role is EventRole.QUICKNESS_HEAL

    def test_duplicate_signup_is_rejected(self, store: EventStore) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )

        with pytest.raises(ValueError, match="already signed up"):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=1,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=False,
            )

    def test_remove_signup_returns_the_removed_entry(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )

        removed = store.remove_signup(occurrence.occurrence_id, 1)

        assert removed is not None
        assert removed.role is EventRole.DPS
        assert store.get_signup(occurrence.occurrence_id, 1) is None
        assert store.remove_signup(occurrence.occurrence_id, 1) is None

    def test_update_signup_roles_preserves_the_signup_time(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        signed_up_at = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.QUICKNESS_DPS,
            assigned_role=EventRole.QUICKNESS_DPS,
            flex_roles=(),
            waitlisted=False,
            now=signed_up_at,
        )

        store.update_signup_roles(
            occurrence.occurrence_id,
            1,
            role=EventRole.ALACRITY_DPS,
            flex_roles=(EventRole.DPS,),
            assigned_role=EventRole.ALACRITY_DPS,
            waitlisted=False,
        )

        updated = store.get_signup(occurrence.occurrence_id, 1)
        assert updated is not None
        assert updated.role is EventRole.ALACRITY_DPS
        assert updated.flex_roles == (EventRole.DPS,)
        assert updated.assigned_role is EventRole.ALACRITY_DPS
        assert not updated.waitlisted
        # Queue priority rides on this timestamp; an edit must never reset it.
        assert updated.signed_up_at == signed_up_at

    def test_set_signup_edit_tokens_round_trips(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        spent_at = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)

        store.set_signup_edit_tokens(occurrence.occurrence_id, 1, 2.0, spent_at)

        updated = store.get_signup(occurrence.occurrence_id, 1)
        assert updated is not None
        assert updated.edit_tokens == 2.0
        assert updated.edit_tokens_updated_at == spent_at

    def test_set_signup_edit_tokens_missing_row_raises(
        self,
        store: EventStore,
    ) -> None:
        with pytest.raises(ValueError, match="not signed up"):
            store.set_signup_edit_tokens(
                1,
                1,
                2.0,
                datetime(2027, 1, 1, tzinfo=UTC),
            )

    def test_update_signup_roles_missing_row_raises(
        self,
        store: EventStore,
    ) -> None:
        with pytest.raises(ValueError, match="not signed up"):
            store.update_signup_roles(
                1,
                1,
                role=EventRole.DPS,
                flex_roles=(),
                assigned_role=None,
                waitlisted=True,
            )

    def test_apply_roster_assignments_updates_all_rows_at_once(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.QUICKNESS_DPS,
            assigned_role=EventRole.QUICKNESS_DPS,
            flex_roles=(EventRole.DPS,),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=2,
            role=EventRole.QUICKNESS_DPS,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )

        # One reshuffle plus one promotion, exactly what admitting a rigid
        # signup over a seated flexer produces.
        store.apply_roster_assignments(
            occurrence.occurrence_id,
            [
                RosterAssignment(
                    discord_user_id=1,
                    role=EventRole.QUICKNESS_DPS,
                    assigned_role=EventRole.DPS,
                    waitlisted=False,
                ),
                RosterAssignment(
                    discord_user_id=2,
                    role=EventRole.QUICKNESS_DPS,
                    assigned_role=EventRole.QUICKNESS_DPS,
                    waitlisted=False,
                ),
            ],
        )

        moved = store.get_signup(occurrence.occurrence_id, 1)
        assert moved is not None
        assert moved.assigned_role is EventRole.DPS
        assert not moved.waitlisted
        promoted = store.get_signup(occurrence.occurrence_id, 2)
        assert promoted is not None
        assert promoted.assigned_role is EventRole.QUICKNESS_DPS
        assert not promoted.waitlisted

    def test_apply_roster_assignments_missing_row_rolls_back_the_batch(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.QUICKNESS_DPS,
            assigned_role=EventRole.QUICKNESS_DPS,
            flex_roles=(EventRole.DPS,),
            waitlisted=False,
        )

        with pytest.raises(ValueError, match="no longer exists"):
            store.apply_roster_assignments(
                occurrence.occurrence_id,
                [
                    RosterAssignment(
                        discord_user_id=1,
                        role=EventRole.QUICKNESS_DPS,
                        assigned_role=EventRole.DPS,
                        waitlisted=False,
                    ),
                    RosterAssignment(
                        discord_user_id=99,
                        role=EventRole.DPS,
                        assigned_role=EventRole.DPS,
                        waitlisted=False,
                    ),
                ],
            )

        # The existing row's change must not survive a partial batch, or a
        # half-reshuffled roster would be left behind.
        untouched = store.get_signup(occurrence.occurrence_id, 1)
        assert untouched is not None
        assert untouched.assigned_role is EventRole.QUICKNESS_DPS

    def test_apply_roster_assignments_empty_batch_is_a_no_op(
        self,
        store: EventStore,
    ) -> None:
        store.apply_roster_assignments(1, [])

    def test_get_signups_breaks_signup_time_ties_by_user_id(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        shared_time = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)
        for user_id in (7, 3, 5):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
                now=shared_time,
            )

        signups = store.get_signups(occurrence.occurrence_id)

        # Seating priority is decided by this order, so a timestamp collision
        # must not fall back to unspecified row order.
        assert [signup.discord_user_id for signup in signups] == [3, 5, 7]


class TestEventStorePreferences:
    def test_preference_round_trip_and_overwrite(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)

        assert store.get_signup_preference(event.event_id, 1) is None

        store.set_signup_preference(
            event.event_id,
            1,
            EventRole.ALACRITY_HEAL,
            (EventRole.DPS,),
            PreferenceMode.REMEMBER,
        )
        preference = store.get_signup_preference(event.event_id, 1)

        assert preference is not None
        assert preference.event_id == event.event_id
        assert preference.role is EventRole.ALACRITY_HEAL
        assert preference.flex_roles == (EventRole.DPS,)
        assert preference.mode is PreferenceMode.REMEMBER

        store.set_signup_preference(
            event.event_id,
            1,
            None,
            (),
            PreferenceMode.NEVER_ASK,
        )
        preference = store.get_signup_preference(event.event_id, 1)

        assert preference is not None
        assert preference.role is None
        assert preference.mode is PreferenceMode.NEVER_ASK

    def test_preferences_are_kept_per_event(self, store: EventStore) -> None:
        remembered = create_event(store)
        other = create_event(store, title="Another Run")
        store.set_signup_preference(
            remembered.event_id,
            1,
            EventRole.ALACRITY_HEAL,
            (),
            PreferenceMode.REMEMBER,
        )

        # The memory belongs to the event it was recorded for, so the member
        # is still asked the first time they sign up for anything else.
        assert store.get_signup_preference(other.event_id, 1) is None
        assert store.get_signup_preference(remembered.event_id, 2) is None

        store.set_signup_preference(
            other.event_id,
            1,
            EventRole.DPS,
            (),
            PreferenceMode.REMEMBER,
        )
        first = store.get_signup_preference(remembered.event_id, 1)
        second = store.get_signup_preference(other.event_id, 1)

        assert first is not None and first.role is EventRole.ALACRITY_HEAL
        assert second is not None and second.role is EventRole.DPS

    def test_a_deleted_event_cannot_be_given_a_preference(
        self,
        store: EventStore,
    ) -> None:
        # A remember prompt can sit open until it times out, so the event it
        # speaks for can be deleted before the member answers.
        event = create_event(store)
        store.delete_event(event.event_id)

        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.ALACRITY_HEAL,
            (),
            PreferenceMode.REMEMBER,
        )

        assert store.get_signup_preference(event.event_id, 42) is None
        # SQLite hands a deleted event's id to the next event created, and it
        # does not enforce the foreign key, so an orphan row would have been
        # inherited here - seating a member who was never asked.
        replacement = create_event(store, title="Reused id")
        assert replacement.event_id == event.event_id
        assert store.get_signup_preference(replacement.event_id, 42) is None

    def test_deleting_an_event_drops_its_preferences(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        store.set_signup_preference(
            event.event_id,
            1,
            EventRole.DPS,
            (),
            PreferenceMode.REMEMBER,
        )

        store.delete_event(event.event_id)

        assert store.get_signup_preference(event.event_id, 1) is None


class TestEventStoreAutoSignups:
    def test_auto_signup_round_trip(self, store: EventStore) -> None:
        event = create_event(store)

        assert store.get_auto_signup(event.event_id, 1) is None

        store.set_auto_signup(
            event.event_id,
            1,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (EventRole.QUICKNESS_DPS,),
        )
        entry = store.get_auto_signup(event.event_id, 1)

        assert entry is not None
        assert entry.choice is AutoSignupChoice.YES
        assert entry.role is EventRole.DPS
        assert entry.flex_roles == (EventRole.QUICKNESS_DPS,)

    def test_auto_signup_entries_only_include_yes_choices(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        store.set_auto_signup(
            event.event_id,
            1,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        store.set_auto_signup(
            event.event_id,
            2,
            AutoSignupChoice.NO,
            None,
            (),
        )
        store.set_auto_signup(
            event.event_id,
            3,
            AutoSignupChoice.NEVER_ASK,
            None,
            (),
        )

        entries = store.get_auto_signup_entries(event.event_id)

        assert [entry.discord_user_id for entry in entries] == [1]

    def test_member_auto_signups_span_events_and_skip_other_choices(
        self,
        store: EventStore,
    ) -> None:
        raid = create_event(store, title="Raid")
        fractals = create_event(store, title="Fractals")
        declined = create_event(store, title="Strikes")
        store.set_auto_signup(
            raid.event_id,
            1,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (EventRole.QUICKNESS_DPS,),
        )
        store.set_auto_signup(
            fractals.event_id,
            1,
            AutoSignupChoice.YES,
            EventRole.ALACRITY_HEAL,
            (),
        )
        store.set_auto_signup(
            declined.event_id,
            1,
            AutoSignupChoice.NO,
            None,
            (),
        )
        store.set_auto_signup(
            raid.event_id,
            2,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        entries = store.get_member_auto_signups(1)

        assert sorted(entries) == sorted([raid.event_id, fractals.event_id])
        assert entries[raid.event_id].discord_user_id == 1
        assert entries[raid.event_id].flex_roles == (
            EventRole.QUICKNESS_DPS,
        )
        assert entries[fractals.event_id].role is EventRole.ALACRITY_HEAL
        assert store.get_member_auto_signups(3) == {}


class TestEventStoreOccurrenceRange:
    def test_range_is_inclusive_start_exclusive_end(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        before = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 29, 20, 0, tzinfo=UTC),
        )
        at_start = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 0, 0, tzinfo=UTC),
        )
        inside = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 31, 20, 0, tzinfo=UTC),
        )
        at_end = store.create_occurrence(
            event.event_id,
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
        )

        results = store.get_occurrences_between(
            datetime(2027, 1, 30, 0, 0, tzinfo=UTC),
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
        )

        occurrence_ids = [
            occurrence.occurrence_id for _, occurrence in results
        ]
        assert occurrence_ids == [
            at_start.occurrence_id,
            inside.occurrence_id,
        ]
        assert before.occurrence_id not in occurrence_ids
        assert at_end.occurrence_id not in occurrence_ids

    def test_results_are_ordered_and_paired_with_events(
        self,
        store: EventStore,
    ) -> None:
        first_event = create_event(store, title="First")
        second_event = create_event(store, title="Second")
        later = store.create_occurrence(
            second_event.event_id,
            datetime(2027, 1, 31, 20, 0, tzinfo=UTC),
        )
        earlier = store.create_occurrence(
            first_event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )

        results = store.get_occurrences_between(
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
        )

        assert [
            (event.event_id, occurrence.occurrence_id)
            for event, occurrence in results
        ] == [
            (first_event.event_id, earlier.occurrence_id),
            (second_event.event_id, later.occurrence_id),
        ]

    def test_cancelled_events_are_excluded(self, tmp_path: Path) -> None:
        db_path = str(tmp_path / "gw2bot.db")
        store = EventStore(db_path)
        try:
            event = create_event(store)
            store.create_occurrence(event.event_id, START)
            engine = create_database_engine(db_path)
            with engine.begin() as connection:
                connection.execute(
                    text("UPDATE gw2_events SET cancelled = 1"),
                )
            engine.dispose()

            results = store.get_occurrences_between(
                datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
                datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            )
        finally:
            store.close()

        assert results == []


class TestEventStoreCalendarBatches:
    def test_signups_between_groups_by_occurrence_in_range(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        inside = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )
        outside = store.create_occurrence(
            event.event_id,
            datetime(2027, 3, 30, 20, 0, tzinfo=UTC),
        )
        for occurrence_id in (inside.occurrence_id, outside.occurrence_id):
            store.add_signup(
                occurrence_id=occurrence_id,
                discord_user_id=1,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )

        signups = store.get_signups_between(
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
        )

        assert list(signups) == [inside.occurrence_id]
        assert [
            signup.discord_user_id
            for signup in signups[inside.occurrence_id]
        ] == [1]

    def test_signups_between_matches_per_occurrence_lookup(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        for user_id in (1, 2, 3):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=user_id == 3,
            )

        signups = store.get_signups_between(
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
        )

        assert signups[occurrence.occurrence_id] == store.get_signups(
            occurrence.occurrence_id
        )

    def test_signups_between_excludes_cancelled_events(
        self,
        tmp_path: Path,
    ) -> None:
        db_path = str(tmp_path / "gw2bot.db")
        store = EventStore(db_path)
        try:
            event = create_event(store)
            occurrence = store.create_occurrence(event.event_id, START)
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=1,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
            engine = create_database_engine(db_path)
            with engine.begin() as connection:
                connection.execute(text("UPDATE gw2_events SET cancelled = 1"))
            engine.dispose()

            signups = store.get_signups_between(
                datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
                datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            )
        finally:
            store.close()

        assert signups == {}

    def test_latest_occurrence_starts_returns_newest_per_event(
        self,
        store: EventStore,
    ) -> None:
        first = create_event(store, title="First")
        second = create_event(store, title="Second")
        without_occurrences = create_event(store, title="Third")
        store.create_occurrence(
            first.event_id,
            datetime(2027, 1, 10, 20, 0, tzinfo=UTC),
        )
        newest = datetime(2027, 2, 20, 20, 0, tzinfo=UTC)
        store.create_occurrence(first.event_id, newest)
        store.create_occurrence(
            first.event_id,
            datetime(2027, 1, 15, 20, 0, tzinfo=UTC),
        )
        store.create_occurrence(
            second.event_id,
            datetime(2027, 1, 5, 20, 0, tzinfo=UTC),
        )

        starts = store.get_latest_occurrence_starts()

        assert starts[first.event_id] == newest
        assert starts[second.event_id] == datetime(
            2027, 1, 5, 20, 0, tzinfo=UTC
        )
        assert without_occurrences.event_id not in starts


class TestEventStoreLoggingSafety:
    def test_store_logs_never_contain_user_content(
        self,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        title = "SECRET EVENT TITLE"
        description = "SECRET EVENT DESCRIPTION"
        with caplog.at_level("DEBUG"):
            event = create_event(
                store,
                title=title,
                description=description,
            )
            occurrence = store.create_occurrence(event.event_id, START)
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=1,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
            store.remove_signup(occurrence.occurrence_id, 1)
            # Retirement logs its own counts, so it gets the same proof that
            # nothing of the event itself reaches them.
            store.retire_event(event.event_id, [occurrence.occurrence_id])

        assert title not in caplog.text
        assert description not in caplog.text

    def test_snapshot_logs_never_contain_user_content(
        self,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # A snapshot carries the whole event, so keeping, restoring and
        # purging one must log no more of it than the event's own writes do.
        title = "SECRET EVENT TITLE"
        description = "SECRET EVENT DESCRIPTION"
        with caplog.at_level("DEBUG"):
            event = create_event(
                store,
                title=title,
                description=description,
            )
            store.create_occurrence(event.event_id, START)
            edit_title(
                store,
                event.event_id,
                "SECRET EDITED TITLE",
                remember_previous=True,
            )
            store.delete_event(event.event_id, remember=True)
            store.restore_deleted_event(event.event_id)
            store.purge_snapshots(datetime.now(UTC) + timedelta(days=8))

        assert title not in caplog.text
        assert description not in caplog.text
        assert "SECRET EDITED TITLE" not in caplog.text
        assert "Restored a deleted event" in caplog.text


class TestEventStoreMaxParticipants:
    def test_the_cap_round_trips_through_create_and_update(
        self,
        store: EventStore,
    ) -> None:
        created = create_event(
            store,
            category=EventCategory.OPEN_WORLD,
            max_participants=120,
        )
        loaded = store.get_event(created.event_id)
        assert loaded is not None
        assert loaded.max_participants == 120
        assert loaded.capacity.total == 120

        updated = store.update_event(
            event_id=created.event_id,
            category=created.category,
            title=created.title,
            description=created.description,
            channel_id=created.channel_id,
            leader_discord_id=created.leader_discord_id,
            start_time=created.start_time,
            duration_minutes=created.duration_minutes,
            repeat_frequency=created.repeat_frequency,
            repeat_days=created.repeat_days,
            max_participants=0,
        )

        # Zero is a cap of its own, distinct from the category's default:
        # it lifts the cap altogether.
        assert updated.max_participants == 0
        assert updated.capacity.total is None
        # An event nobody gave a cap keeps its category's own.
        assert create_event(store).max_participants is None


class TestEventStoreMenteeSlot:
    def make_roster(
        self,
        store: EventStore,
        seated: tuple[int, ...] = (),
        waitlisted: tuple[int, ...] = (),
    ) -> int:
        event = create_event(
            store,
            category=EventCategory.WVW,
            mentee_enabled=True,
        )
        occurrence = store.create_occurrence(event.event_id, START)
        for user_id in (*seated, *waitlisted):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=user_id in waitlisted,
            )
        return occurrence.occurrence_id

    def status(
        self,
        store: EventStore,
        occurrence_id: int,
        user_id: int,
    ) -> MenteeStatus:
        signup = store.get_signup(occurrence_id, user_id)
        assert signup is not None
        return signup.mentee

    def ask(
        self,
        store: EventStore,
        occurrence_id: int,
        user_id: int,
        minutes: int,
    ) -> MenteeStatus:
        return store.set_signup_mentee(
            occurrence_id,
            user_id,
            True,
            START - timedelta(days=1) + timedelta(minutes=minutes),
        ).mentee

    def test_the_setting_round_trips_through_create_and_update(
        self,
        store: EventStore,
    ) -> None:
        created = create_event(store, mentee_enabled=True)
        loaded = store.get_event(created.event_id)
        assert loaded is not None
        assert loaded.mentee_enabled is True

        updated = store.update_event(
            event_id=created.event_id,
            category=created.category,
            title=created.title,
            description=created.description,
            channel_id=created.channel_id,
            leader_discord_id=created.leader_discord_id,
            start_time=created.start_time,
            duration_minutes=created.duration_minutes,
            repeat_frequency=created.repeat_frequency,
            repeat_days=created.repeat_days,
        )

        assert updated.mentee_enabled is False
        # An event nobody turned it on for does not offer one.
        assert create_event(store).mentee_enabled is False

    def test_the_first_seated_member_to_ask_holds_it_and_the_rest_wait(
        self,
        store: EventStore,
    ) -> None:
        occurrence_id = self.make_roster(store, seated=(1, 2, 3))

        assert self.ask(store, occurrence_id, 2, 0) is MenteeStatus.MENTEE
        assert self.ask(store, occurrence_id, 3, 5) is MenteeStatus.WAITLISTED
        assert self.ask(store, occurrence_id, 1, 10) is MenteeStatus.WAITLISTED

        signup = store.get_signup(occurrence_id, 3)
        assert signup is not None
        # The ask is timed when it was made, which orders the waitlist.
        assert signup.mentee_requested_at == (
            START - timedelta(days=1) + timedelta(minutes=5)
        )
        # A member without a claim is untouched by any of it.
        store.add_signup(
            occurrence_id=occurrence_id,
            discord_user_id=4,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        assert self.status(store, occurrence_id, 4) is MenteeStatus.NONE

    def test_asking_again_keeps_the_place_in_the_queue(
        self,
        store: EventStore,
    ) -> None:
        occurrence_id = self.make_roster(store, seated=(1, 2, 3))
        self.ask(store, occurrence_id, 1, 0)
        self.ask(store, occurrence_id, 2, 5)
        self.ask(store, occurrence_id, 3, 10)

        # Asking again later must not move the member behind anybody.
        self.ask(store, occurrence_id, 2, 60)
        store.set_signup_mentee(occurrence_id, 1, False)

        assert self.status(store, occurrence_id, 2) is MenteeStatus.MENTEE
        assert self.status(store, occurrence_id, 3) is MenteeStatus.WAITLISTED

    def test_a_member_without_a_seat_waits_even_for_a_free_slot(
        self,
        store: EventStore,
    ) -> None:
        occurrence_id = self.make_roster(store, seated=(1,), waitlisted=(2,))

        assert self.ask(store, occurrence_id, 2, 0) is MenteeStatus.WAITLISTED

        # A promotion into a seat is what hands them the slot.
        store.apply_roster_assignments(
            occurrence_id,
            [RosterAssignment(2, None, None, False)],
        )

        assert self.status(store, occurrence_id, 2) is MenteeStatus.MENTEE

    def test_a_seated_mentee_is_not_displaced_by_an_earlier_ask(
        self,
        store: EventStore,
    ) -> None:
        occurrence_id = self.make_roster(store, seated=(1,), waitlisted=(2,))
        self.ask(store, occurrence_id, 2, 0)
        self.ask(store, occurrence_id, 1, 5)
        assert self.status(store, occurrence_id, 1) is MenteeStatus.MENTEE

        store.apply_roster_assignments(
            occurrence_id,
            [RosterAssignment(2, None, None, False)],
        )

        # Member 2 asked first, but member 1 already holds the slot.
        assert self.status(store, occurrence_id, 1) is MenteeStatus.MENTEE
        assert self.status(store, occurrence_id, 2) is MenteeStatus.WAITLISTED

    def test_signing_out_hands_the_slot_to_the_next_seated_member(
        self,
        store: EventStore,
    ) -> None:
        occurrence_id = self.make_roster(
            store,
            seated=(1, 3),
            waitlisted=(2,),
        )
        self.ask(store, occurrence_id, 1, 0)
        self.ask(store, occurrence_id, 2, 5)
        self.ask(store, occurrence_id, 3, 10)

        store.remove_signup(occurrence_id, 1)

        # Member 2 asked before member 3 but has no seat to co-lead from.
        assert self.status(store, occurrence_id, 3) is MenteeStatus.MENTEE
        assert self.status(store, occurrence_id, 2) is MenteeStatus.WAITLISTED

    def test_withdrawing_clears_the_claim_and_hands_the_slot_on(
        self,
        store: EventStore,
    ) -> None:
        occurrence_id = self.make_roster(store, seated=(1, 2))
        self.ask(store, occurrence_id, 1, 0)
        self.ask(store, occurrence_id, 2, 5)

        withdrawn = store.set_signup_mentee(occurrence_id, 1, False)

        assert withdrawn.mentee is MenteeStatus.NONE
        assert withdrawn.mentee_requested_at is None
        # Still on the roster: only the claim went.
        assert not withdrawn.waitlisted
        assert self.status(store, occurrence_id, 2) is MenteeStatus.MENTEE

    def test_a_mentee_who_loses_their_seat_hands_the_slot_on(
        self,
        store: EventStore,
    ) -> None:
        occurrence_id = self.make_roster(store, seated=(1, 2))
        store.update_signup_roles(
            occurrence_id,
            1,
            role=EventRole.DPS,
            flex_roles=(),
            assigned_role=EventRole.DPS,
            waitlisted=False,
        )
        self.ask(store, occurrence_id, 1, 0)
        self.ask(store, occurrence_id, 2, 5)

        store.update_signup_roles(
            occurrence_id,
            1,
            role=EventRole.DPS,
            flex_roles=(),
            assigned_role=None,
            waitlisted=True,
        )

        assert self.status(store, occurrence_id, 1) is MenteeStatus.WAITLISTED
        assert self.status(store, occurrence_id, 2) is MenteeStatus.MENTEE

    def test_handing_the_lead_to_the_mentee_passes_the_slot_on(
        self,
        store: EventStore,
    ) -> None:
        occurrence_id = self.make_roster(store, seated=(1, 2))
        self.ask(store, occurrence_id, 1, 0)
        self.ask(store, occurrence_id, 2, 5)
        occurrence = store.get_occurrence(occurrence_id)
        assert occurrence is not None
        event = store.get_event(occurrence.event_id)
        assert event is not None

        store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=1,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
            mentee_enabled=True,
        )

        # The leader cannot be their own mentee: the claim goes, and so does
        # the slot, to the next in line.
        leader = store.get_signup(occurrence_id, 1)
        assert leader is not None
        assert leader.mentee is MenteeStatus.NONE
        assert leader.mentee_requested_at is None
        assert self.status(store, occurrence_id, 2) is MenteeStatus.MENTEE

    def test_the_leader_cannot_claim_the_slot(
        self,
        store: EventStore,
    ) -> None:
        # The fixture event is led by member 42.
        occurrence_id = self.make_roster(store, seated=(42,))

        assert self.ask(store, occurrence_id, 42, 0) is MenteeStatus.NONE

    def test_a_claim_needs_a_signup(self, store: EventStore) -> None:
        occurrence_id = self.make_roster(store)

        with pytest.raises(ValueError, match="not signed up"):
            store.set_signup_mentee(occurrence_id, 1, True)

    def test_never_ask_again_is_stored_per_event_and_can_be_undone(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, mentee_enabled=True)
        other = create_event(store, mentee_enabled=True)

        store.set_mentee_question_declined(event.event_id, 7, True)

        assert store.mentee_question_declined(event.event_id, 7)
        assert not store.mentee_question_declined(other.event_id, 7)
        assert not store.mentee_question_declined(event.event_id, 8)
        # Declining twice is harmless.
        store.set_mentee_question_declined(event.event_id, 7, True)

        store.set_mentee_question_declined(event.event_id, 7, False)

        assert not store.mentee_question_declined(event.event_id, 7)

    def test_never_ask_again_is_not_stored_for_a_deleted_event(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, mentee_enabled=True)
        store.delete_event(event.event_id)

        store.set_mentee_question_declined(event.event_id, 7, True)

        # SQLite hands the id to the next event created, which must not
        # inherit an answer nobody gave it.
        reused = create_event(store, mentee_enabled=True)
        assert reused.event_id == event.event_id
        assert not store.mentee_question_declined(reused.event_id, 7)

    def test_deleting_or_retiring_an_event_drops_its_answers(
        self,
        store: EventStore,
    ) -> None:
        deleted = create_event(store, mentee_enabled=True)
        retired = create_event(store, mentee_enabled=True)
        kept = create_event(store, mentee_enabled=True)
        for event in (deleted, retired, kept):
            store.set_mentee_question_declined(event.event_id, 7, True)

        store.delete_event(deleted.event_id)
        store.retire_event(retired.event_id, [])

        assert not store.mentee_question_declined(deleted.event_id, 7)
        assert not store.mentee_question_declined(retired.event_id, 7)
        assert store.mentee_question_declined(kept.event_id, 7)


class TestEventStoreRunHistory:
    # A moment after the default event's 90-minute run has ended.
    AFTER = START + timedelta(hours=2)

    def seat(
        self,
        store: EventStore,
        occurrence_id: int,
        user_id: int,
        *,
        waitlisted: bool = False,
    ) -> None:
        store.add_signup(
            occurrence_id=occurrence_id,
            discord_user_id=user_id,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=waitlisted,
        )

    def test_ending_a_run_records_it_with_its_roster(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(
            store,
            category=EventCategory.WVW,
            title="Tuesday Reset",
            leader_discord_id=42,
            requirements="Bring a siege golem.",
            mentee_enabled=True,
        )
        occurrence = store.create_occurrence(event.event_id, START)
        self.seat(store, occurrence.occurrence_id, 7)
        self.seat(store, occurrence.occurrence_id, 8)
        self.seat(store, occurrence.occurrence_id, 9, waitlisted=True)
        store.set_signup_mentee(occurrence.occurrence_id, 7, True, START)
        store.set_signup_mentee(occurrence.occurrence_id, 8, True, START)

        store.set_occurrence_status(
            occurrence.occurrence_id, EventStatus.OVER, self.AFTER
        )

        [run] = store.get_event_runs(
            START.timestamp(), self.AFTER.timestamp()
        )
        assert run.occurrence_id == occurrence.occurrence_id
        assert run.event_id == event.event_id
        assert run.title == "Tuesday Reset"
        assert run.category == EventCategory.WVW.value
        assert run.leader_discord_id == 42
        assert run.requirements == "Bring a siege golem."
        assert run.mentee_enabled is True
        assert run.started_at == START.timestamp()
        # A window counts a run by its scheduled end.
        assert run.ended_at == (START + timedelta(minutes=90)).timestamp()
        assert run.duration_minutes == 90
        assert [
            (entry.discord_user_id, entry.waitlisted, entry.mentee)
            for entry in run.participants
        ] == [
            (7, False, MenteeStatus.MENTEE),
            (8, False, MenteeStatus.WAITLISTED),
            (9, True, MenteeStatus.NONE),
        ]

    def test_a_run_is_recorded_once_however_often_it_is_ended(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)

        for _ in range(3):
            store.set_occurrence_status(
                occurrence.occurrence_id, EventStatus.OVER, self.AFTER
            )

        assert len(
            store.get_event_runs(START.timestamp(), self.AFTER.timestamp())
        ) == 1

    def test_the_record_keeps_the_event_as_it_was_run(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, title="Before")
        occurrence = store.create_occurrence(event.event_id, START)
        store.set_occurrence_status(
            occurrence.occurrence_id, EventStatus.OVER, self.AFTER
        )

        store.update_event(
            event_id=event.event_id,
            category=event.category,
            title="After",
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=99,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        [run] = store.get_event_runs(
            START.timestamp(), self.AFTER.timestamp()
        )
        assert (run.title, run.leader_discord_id) == ("Before", 42)

    def test_other_statuses_record_nothing(self, store: EventStore) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)

        for status in (
            EventStatus.OPEN,
            EventStatus.FULL,
            EventStatus.ONGOING,
        ):
            store.set_occurrence_status(
                occurrence.occurrence_id, status, self.AFTER
            )

        assert store.get_event_runs(0, self.AFTER.timestamp()) == []

    def test_a_run_retired_before_it_started_is_not_recorded(
        self,
        store: EventStore,
    ) -> None:
        # Its post was deleted ahead of the run, which retires it as OVER
        # without anything saying it was ever played.
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)

        store.set_occurrence_status(
            occurrence.occurrence_id,
            EventStatus.OVER,
            START - timedelta(minutes=1),
        )

        assert store.get_event_runs(0, self.AFTER.timestamp()) == []

    def test_a_cancelled_run_leaves_no_history(
        self,
        store: EventStore,
    ) -> None:
        # Cancelling deletes the occurrence rather than ending it, so it is
        # never counted as a run.
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)

        store.delete_occurrence(occurrence.occurrence_id)

        assert store.get_event_runs(0, self.AFTER.timestamp()) == []

    def test_a_recorded_run_outlives_its_occurrence_and_event(
        self,
        store: EventStore,
    ) -> None:
        # A run superseded under "delete previous on repeat" loses its row,
        # and a deleted event loses everything; the run still happened.
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        self.seat(store, occurrence.occurrence_id, 7)
        store.set_occurrence_status(
            occurrence.occurrence_id, EventStatus.OVER, self.AFTER
        )

        store.delete_occurrence(occurrence.occurrence_id)
        store.delete_event(event.event_id)

        [run] = store.get_event_runs(0, self.AFTER.timestamp())
        assert [entry.discord_user_id for entry in run.participants] == [7]

    def test_a_reused_occurrence_id_records_its_own_run(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        first = store.create_occurrence(event.event_id, START)
        store.set_occurrence_status(
            first.occurrence_id, EventStatus.OVER, self.AFTER
        )
        store.delete_occurrence(first.occurrence_id)

        # SQLite hands the deleted row's id to the next one created.
        later = START + timedelta(days=7)
        second = store.create_occurrence(event.event_id, later)
        assert second.occurrence_id == first.occurrence_id
        store.set_occurrence_status(
            second.occurrence_id,
            EventStatus.OVER,
            later + timedelta(hours=2),
        )

        runs = store.get_event_runs(
            0, (later + timedelta(hours=2)).timestamp()
        )
        assert [run.started_at for run in runs] == [
            START.timestamp(),
            later.timestamp(),
        ]

    def test_a_reused_event_id_is_told_apart_by_its_creation(
        self,
        store: EventStore,
    ) -> None:
        deleted = create_event(store, now=START - timedelta(days=30))
        first = store.create_occurrence(deleted.event_id, START)
        store.set_occurrence_status(
            first.occurrence_id, EventStatus.OVER, self.AFTER
        )
        store.delete_occurrence(first.occurrence_id)
        store.delete_event(deleted.event_id)

        later = START + timedelta(days=7)
        reused = create_event(store, now=START + timedelta(days=1))
        assert reused.event_id == deleted.event_id
        second = store.create_occurrence(reused.event_id, later)
        store.set_occurrence_status(
            second.occurrence_id, EventStatus.OVER, later + timedelta(hours=2)
        )

        runs = store.get_event_runs(
            0, (later + timedelta(hours=2)).timestamp()
        )
        assert [run.event_id for run in runs] == [deleted.event_id] * 2
        assert len({run.event_created_at for run in runs}) == 2

    def test_retiring_an_event_records_the_runs_it_ends(
        self,
        store: EventStore,
    ) -> None:
        # A run that finished before the maintenance pass caught up with it
        # is ended by the retirement instead, and counts the same.
        start = datetime.now(UTC) - timedelta(hours=3)
        event = create_event(store, start_time=start)
        finished = store.create_occurrence(event.event_id, start)
        upcoming = store.create_occurrence(
            event.event_id, start + timedelta(days=1)
        )

        store.retire_event(event.event_id, [upcoming.occurrence_id])

        [run] = store.get_event_runs(0, datetime.now(UTC).timestamp())
        assert run.occurrence_id == finished.occurrence_id

    def test_the_window_is_read_by_when_runs_ended(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        ends: list[float] = []
        for day in range(3):
            start = START + timedelta(days=day)
            occurrence = store.create_occurrence(event.event_id, start)
            store.set_occurrence_status(
                occurrence.occurrence_id,
                EventStatus.OVER,
                start + timedelta(hours=2),
            )
            ends.append((start + timedelta(minutes=90)).timestamp())

        runs = store.get_event_runs(ends[1], ends[2] - 1)

        assert [run.ended_at for run in runs] == [ends[1]]

    def test_mentee_completions_count_the_whole_history(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.WVW)
        ends: list[float] = []
        for day, holder in enumerate((7, 7, 8)):
            start = START + timedelta(days=day)
            occurrence = store.create_occurrence(event.event_id, start)
            self.seat(store, occurrence.occurrence_id, holder)
            store.set_signup_mentee(
                occurrence.occurrence_id, holder, True, start
            )
            store.set_occurrence_status(
                occurrence.occurrence_id,
                EventStatus.OVER,
                start + timedelta(hours=2),
            )
            ends.append((start + timedelta(minutes=90)).timestamp())

        assert store.get_mentee_completions(ends[-1]) == {7: 2, 8: 1}
        # Nothing ends after the moment asked about counts yet.
        assert store.get_mentee_completions(ends[0]) == {7: 1}


def edit_title(
    store: EventStore,
    event_id: int,
    title: str,
    *,
    remember_previous: bool = False,
    consume_snapshot: bool = False,
    now: datetime | None = None,
):
    event = store.get_event(event_id)
    assert event is not None
    return store.update_event(
        event_id=event_id,
        category=event.category,
        title=title,
        description=event.description,
        channel_id=event.channel_id,
        leader_discord_id=event.leader_discord_id,
        start_time=event.start_time,
        duration_minutes=event.duration_minutes,
        repeat_frequency=event.repeat_frequency,
        repeat_days=event.repeat_days,
        remember_previous=remember_previous,
        consume_snapshot=consume_snapshot,
        now=now,
    )


class TestEventStoreSnapshots:
    def test_an_edit_keeps_the_event_as_it_was(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        taken = datetime(2027, 1, 2, tzinfo=UTC)

        edit_title(
            store,
            event.event_id,
            "Renamed",
            remember_previous=True,
            now=taken,
        )

        snapshot = store.get_snapshot(event.event_id, taken)
        assert snapshot is not None
        assert snapshot.kind is SnapshotKind.EDIT
        assert snapshot.taken_at == taken
        assert snapshot.event == event
        assert snapshot.removed_runs == ()

    def test_an_edit_without_the_flag_keeps_nothing(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)

        edit_title(store, event.event_id, "Renamed")

        assert store.get_snapshot(event.event_id) is None

    def test_a_save_that_changes_nothing_keeps_the_earlier_edit(
        self,
        store: EventStore,
    ) -> None:
        # Pressing Save on an edit preview nobody changed must not throw away
        # the edit that can still be undone.
        event = create_event(store)
        edit_title(store, event.event_id, "Renamed", remember_previous=True)

        edit_title(store, event.event_id, "Renamed", remember_previous=True)

        snapshot = store.get_snapshot(event.event_id)
        assert snapshot is not None
        assert snapshot.event.title == event.title

    def test_only_the_latest_edit_is_kept(self, store: EventStore) -> None:
        event = create_event(store)
        edit_title(store, event.event_id, "First", remember_previous=True)

        edit_title(store, event.event_id, "Second", remember_previous=True)

        snapshot = store.get_snapshot(event.event_id)
        assert snapshot is not None
        assert snapshot.event.title == "First"

    def test_consuming_the_snapshot_drops_it(self, store: EventStore) -> None:
        event = create_event(store)
        edit_title(store, event.event_id, "Renamed", remember_previous=True)

        edit_title(
            store,
            event.event_id,
            event.title,
            remember_previous=True,
            consume_snapshot=True,
        )

        assert store.get_snapshot(event.event_id) is None

    def test_a_snapshot_expires_after_a_week(self, store: EventStore) -> None:
        event = create_event(store)
        taken = datetime(2027, 1, 2, tzinfo=UTC)
        edit_title(
            store,
            event.event_id,
            "Renamed",
            remember_previous=True,
            now=taken,
        )

        assert store.get_snapshot(
            event.event_id,
            taken + timedelta(days=7) - timedelta(seconds=1),
        ) is not None
        assert store.get_snapshot(
            event.event_id,
            taken + timedelta(days=7, seconds=1),
        ) is None
        assert store.get_snapshots(taken + timedelta(days=7, seconds=1)) == []

    def test_purge_drops_only_expired_snapshots(
        self,
        store: EventStore,
    ) -> None:
        old = create_event(store)
        recent = create_event(store)
        taken = datetime(2027, 1, 2, tzinfo=UTC)
        edit_title(
            store,
            old.event_id,
            "Old",
            remember_previous=True,
            now=taken,
        )
        edit_title(
            store,
            recent.event_id,
            "Recent",
            remember_previous=True,
            now=taken + timedelta(days=5),
        )
        later = taken + timedelta(days=8)

        assert store.purge_snapshots(later) == 1
        assert store.purge_snapshots(later) == 0

        assert store.get_snapshot(old.event_id, taken) is None
        assert store.get_snapshot(recent.event_id, later) is not None

    def test_snapshots_are_listed_newest_first(
        self,
        store: EventStore,
    ) -> None:
        first = create_event(store)
        second = create_event(store)
        taken = datetime(2027, 1, 2, tzinfo=UTC)
        edit_title(
            store,
            first.event_id,
            "A",
            remember_previous=True,
            now=taken,
        )
        edit_title(
            store,
            second.event_id,
            "B",
            remember_previous=True,
            now=taken + timedelta(hours=1),
        )

        listed = store.get_snapshots(taken + timedelta(hours=2))

        assert [snapshot.event.event_id for snapshot in listed] == [
            second.event_id,
            first.event_id,
        ]

    def test_an_unreadable_snapshot_is_skipped(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        edit_title(store, event.event_id, "Renamed", remember_previous=True)
        with store._engine.begin() as connection:
            connection.execute(
                text("UPDATE gw2_event_snapshots SET payload = 'not json'")
            )

        assert store.get_snapshot(event.event_id) is None
        assert store.get_snapshots() == []

    def test_a_deletion_keeps_everything_it_removes(
        self,
        store: EventStore,
    ) -> None:
        now = datetime.now(UTC)
        event = create_event(
            store,
            start_time=now + timedelta(days=1),
            repeat_frequency=RepeatFrequency.WEEKLY,
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )

        store.delete_event(event.event_id, remember=True, now=now)

        assert store.get_event(event.event_id) is None
        snapshot = store.get_snapshot(event.event_id, now)
        assert snapshot is not None
        assert snapshot.kind is SnapshotKind.DELETE
        assert snapshot.event == event
        assert [
            (run.start_time, run.signups) for run in snapshot.removed_runs
        ] == [(event.start_time, 1)]

    def test_a_deletion_replaces_an_edit(self, store: EventStore) -> None:
        event = create_event(store)
        edit_title(store, event.event_id, "Renamed", remember_previous=True)

        store.delete_event(event.event_id, remember=True)

        snapshot = store.get_snapshot(event.event_id)
        assert snapshot is not None
        assert snapshot.kind is SnapshotKind.DELETE
        assert snapshot.event.title == "Renamed"

    def test_a_deletion_without_the_flag_drops_the_snapshot(
        self,
        store: EventStore,
    ) -> None:
        # The creation flow's own clean-up of an event it could not post.
        event = create_event(store)
        edit_title(store, event.event_id, "Renamed", remember_previous=True)

        store.delete_event(event.event_id)

        assert store.get_snapshot(event.event_id) is None

    def test_deleting_an_event_already_gone_keeps_its_snapshot(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        store.create_occurrence(event.event_id, event.start_time)
        store.delete_event(event.event_id, remember=True)

        store.delete_event(event.event_id, remember=True)
        store.delete_event(event.event_id)

        snapshot = store.get_snapshot(event.event_id)
        assert snapshot is not None
        assert snapshot.kind is SnapshotKind.DELETE
        assert snapshot.event == event

    def test_restoring_puts_the_event_back_as_it_was(
        self,
        store: EventStore,
    ) -> None:
        now = datetime.now(UTC)
        event = create_event(
            store,
            start_time=now + timedelta(days=1),
            repeat_frequency=RepeatFrequency.WEEKLY,
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=11,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(EventRole.DPS,),
            waitlisted=False,
        )
        store.mark_reminders_handled(occurrence.occurrence_id, [60])
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        store.set_signup_preference(
            event.event_id,
            11,
            EventRole.QUICKNESS_HEAL,
            (EventRole.DPS,),
            PreferenceMode.REMEMBER,
        )
        store.set_mentee_question_declined(event.event_id, 12, True)
        store.delete_event(event.event_id, remember=True, now=now)

        restored = store.restore_deleted_event(event.event_id, now)

        assert restored is not None
        # The same id and creation time, so its footer and its run history
        # are its own again.
        assert restored.event == event
        assert store.get_event(event.event_id) == event
        assert restored.dropped == 0
        assert len(restored.occurrences) == 1
        run = restored.occurrences[0]
        assert run.start_time == event.start_time
        # A new row with no post: the deletion took the old post down.
        assert run.message_id is None
        assert run.thread_id is None
        assert run.status is EventStatus.OPEN
        assert run.needs_refresh is True
        signups = store.get_signups(run.occurrence_id)
        assert [
            (signup.discord_user_id, signup.assigned_role, signup.flex_roles)
            for signup in signups
        ] == [(11, EventRole.QUICKNESS_HEAL, (EventRole.DPS,))]
        assert store.get_handled_reminder_offsets(run.occurrence_id) == {60}
        auto = store.get_auto_signup(event.event_id, 11)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.YES
        preference = store.get_signup_preference(event.event_id, 11)
        assert preference is not None
        assert preference.mode is PreferenceMode.REMEMBER
        assert store.mentee_question_declined(event.event_id, 12)
        assert store.get_snapshot(event.event_id, now) is None

    def test_restoring_leaves_out_runs_that_finished(
        self,
        store: EventStore,
    ) -> None:
        now = datetime.now(UTC)
        event = create_event(
            store,
            start_time=now + timedelta(hours=1),
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.create_occurrence(event.event_id, event.start_time)
        store.create_occurrence(
            event.event_id,
            event.start_time + timedelta(days=1),
        )
        store.delete_event(event.event_id, remember=True, now=now)
        later = now + timedelta(hours=3)

        restored = store.restore_deleted_event(event.event_id, later)

        assert restored is not None
        assert restored.dropped == 1
        assert [run.start_time for run in restored.occurrences] == [
            event.start_time + timedelta(days=1)
        ]

    def test_a_one_off_event_whose_run_is_over_is_not_restored(
        self,
        store: EventStore,
    ) -> None:
        now = datetime.now(UTC)
        event = create_event(store, start_time=now + timedelta(hours=1))
        store.create_occurrence(event.event_id, event.start_time)
        store.delete_event(event.event_id, remember=True, now=now)
        later = now + timedelta(hours=3)

        snapshot = store.get_snapshot(event.event_id, later)
        assert snapshot is not None
        assert not snapshot.can_restore(later)
        assert store.restore_deleted_event(event.event_id, later) is None

        assert store.get_event(event.event_id) is None
        assert store.get_snapshot(event.event_id, later) is not None

    def test_an_edit_is_not_restored_as_a_deletion(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        edit_title(store, event.event_id, "Renamed", remember_previous=True)

        assert store.restore_deleted_event(event.event_id) is None

        stored = store.get_event(event.event_id)
        assert stored is not None
        assert stored.title == "Renamed"

    def test_a_deleted_events_id_is_not_handed_to_a_new_event(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        store.create_occurrence(event.event_id, event.start_time)
        store.delete_event(event.event_id, remember=True)

        newer = create_event(store, title="Someone else's")

        assert newer.event_id == event.event_id + 1
        assert store.restore_deleted_event(event.event_id) is not None
        restored = store.get_event(event.event_id)
        assert restored is not None
        assert restored.title == event.title

    def test_an_id_is_reused_once_nothing_can_restore_it(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        store.delete_event(event.event_id)

        assert create_event(store).event_id == event.event_id

    def test_a_retired_event_keeps_its_row_through_a_restore(
        self,
        store: EventStore,
    ) -> None:
        now = datetime.now(UTC)
        event = create_event(
            store,
            start_time=now - timedelta(days=7),
            repeat_frequency=RepeatFrequency.WEEKLY,
        )
        finished = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(finished.occurrence_id, 1234, 555, 777)
        store.set_occurrence_status(finished.occurrence_id, EventStatus.OVER)
        upcoming = store.create_occurrence(
            event.event_id,
            now + timedelta(days=1),
        )
        store.add_signup(
            occurrence_id=upcoming.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        store.retire_event(
            event.event_id,
            [upcoming.occurrence_id],
            remember=True,
            now=now,
        )

        restored = store.restore_deleted_event(event.event_id, now)

        assert restored is not None
        assert [run.start_time for run in restored.occurrences] == [
            upcoming.start_time
        ]
        assert [
            signup.discord_user_id
            for signup in store.get_signups(
                restored.occurrences[0].occurrence_id
            )
        ] == [11]
        kept = store.get_occurrence(finished.occurrence_id)
        assert kept is not None
        assert kept.status is EventStatus.OVER
        assert [event.event_id for event in store.get_active_events()] == [
            event.event_id
        ]

    def test_retiring_again_keeps_the_snapshot_that_can_restore(
        self,
        store: EventStore,
    ) -> None:
        # `/event delete` on an event already retired removes nothing, and
        # must not replace the snapshot holding the runs the first one did.
        now = datetime.now(UTC)
        event = create_event(
            store,
            start_time=now - timedelta(days=7),
            repeat_frequency=RepeatFrequency.WEEKLY,
        )
        finished = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(finished.occurrence_id, 1234, 555, 777)
        store.set_occurrence_status(finished.occurrence_id, EventStatus.OVER)
        upcoming = store.create_occurrence(
            event.event_id,
            now + timedelta(days=1),
        )
        store.retire_event(
            event.event_id,
            [upcoming.occurrence_id],
            remember=True,
            now=now,
        )

        store.retire_event(event.event_id, [], remember=True)

        snapshot = store.get_snapshot(event.event_id)
        assert snapshot is not None
        assert [run.start_time for run in snapshot.removed_runs] == [
            upcoming.start_time
        ]

