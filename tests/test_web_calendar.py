from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gw2bot.events.models import (
    AutoSignupChoice,
    EventCategory,
    EventRole,
    EventStatus,
    RepeatFrequency,
)
from gw2bot.events.store import EventStore
from gw2bot.web.calendar import (
    LIST_HORIZON,
    LIST_MAX_ENTRIES,
    LIST_PAGE_SIZE,
    PROJECTED_STATUS,
    PROJECTION_ENTRY_CAP,
    PROJECTION_STEP_CAP,
    CalendarEntry,
    EntryFilter,
    EventListPage,
    ListCursor,
    RoleTally,
    ViewerSignup,
    calendar_entries,
    event_list_page,
    ping_group_label,
)

UTC_ZONE = ZoneInfo("UTC")
NOW = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path):
    store = EventStore(str(tmp_path / "gw2bot.db"))
    yield store
    store.close()


def create_event(store: EventStore, **overrides: object):
    parameters: dict = {
        "category": EventCategory.FRACTAL,
        "title": "Kitty Cleanup",
        "description": "Bring food.",
        "channel_id": 1234,
        "leader_discord_id": 42,
        "start_time": datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        "duration_minutes": 90,
        "repeat_frequency": RepeatFrequency.NONE,
        "repeat_days": (),
    }
    parameters.update(overrides)
    return store.create_event(**parameters)


class TestMaterializedEntries:
    def test_includes_range_start_and_excludes_range_end(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        at_start = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 0, 0, tzinfo=UTC),
        )
        store.create_occurrence(
            event.event_id,
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 30, 0, 0, tzinfo=UTC),
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [entry.occurrence_id for entry in entries] == [
            at_start.occurrence_id
        ]

    def test_counts_active_and_waitlisted_signups(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.RAID)
        occurrence = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=2,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=3,
            role=EventRole.DPS,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert len(entries) == 1
        entry = entries[0]
        assert entry.active_count == 2
        assert entry.waitlist_count == 1
        assert entry.roles == (
            RoleTally("Healers", 1),
            RoleTally("DPS", 1),
            RoleTally("Quickness", 1),
            RoleTally("Alacrity", 0),
        )
        assert entry.capacity_total == 10
        assert entry.status == "open"
        assert not entry.projected

    def test_wvw_entry_has_no_roles_and_flat_capacity(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.WVW)
        store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert len(entries) == 1
        entry = entries[0]
        assert entry.roles == ()
        assert entry.capacity_total == 50

    def test_general_entry_reports_an_absent_capacity(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.GENERAL)
        store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert len(entries) == 1
        entry = entries[0]
        assert entry.roles == ()
        # None rather than a number: the page drops the denominator instead of
        # printing a cap the event does not have.
        assert entry.capacity_total is None

    def test_dungeon_entry_lists_no_healer_seat(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.DUNGEON)
        occurrence = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=EventRole.ALACRITY_DPS,
            assigned_role=EventRole.ALACRITY_DPS,
            flex_roles=(),
            waitlisted=False,
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        # A dungeon has no healer seat, so it is not counted as an empty one.
        assert [entry.roles for entry in entries] == [
            (
                RoleTally("DPS", 1),
                RoleTally("Quickness", 0),
                RoleTally("Alacrity", 1),
            )
        ]

    def test_pvp_entry_lists_a_support_and_no_boons(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.PVP)
        occurrence = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )
        for user_id, role in (
            (1, EventRole.SUPPORT),
            (2, EventRole.DPS),
            (3, EventRole.DPS),
        ):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=role,
                assigned_role=role,
                flex_roles=(),
                waitlisted=False,
            )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [entry.roles for entry in entries] == [
            (RoleTally("Support", 1), RoleTally("DPS", 2))
        ]

    def test_fractal_entry_lists_every_seat_kind(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.FRACTAL)
        store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [entry.roles for entry in entries] == [
            (
                RoleTally("Healers", 0),
                RoleTally("DPS", 0),
                RoleTally("Quickness", 0),
                RoleTally("Alacrity", 0),
            )
        ]

    @pytest.mark.parametrize(
        "category",
        [EventCategory.STORY, EventCategory.OPEN_WORLD],
    )
    def test_role_less_entries_list_no_seat_kinds(
        self,
        store: EventStore,
        category: EventCategory,
    ) -> None:
        event = create_event(store, category=category)
        store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [entry.roles for entry in entries] == [()]

    def test_entries_carry_the_requirements(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, requirements="Level 80")
        store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [entry.requirements for entry in entries] == ["Level 80"]

    def test_past_occurrence_is_reported_over(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        store.create_occurrence(
            event.event_id,
            datetime(2026, 12, 1, 20, 0, tzinfo=UTC),
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert len(entries) == 1
        assert entries[0].status == "over"


    def test_a_run_retired_early_reads_as_over(
        self,
        store: EventStore,
    ) -> None:
        # A run retires before its end time when its message turns out to be
        # gone. Derived from the schedule alone it would advertise itself as
        # open until that end - for good, once a deleted event's kept runs
        # leave the maintenance pass.
        event = create_event(store)
        occurrence = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )
        store.set_occurrence_status(occurrence.occurrence_id, EventStatus.OVER)

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 1, 30, 20, 30, tzinfo=UTC),
        )

        assert [entry.status for entry in entries] == [EventStatus.OVER.value]

    def test_keeps_the_runs_of_a_deleted_event(
        self,
        store: EventStore,
    ) -> None:
        # `/event delete` keeps the runs an event has already put on, so the
        # calendar goes on showing them on the days they were run - and
        # projects nothing further for a series that has ended.
        anchor = datetime(2027, 1, 6, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(2,),
        )
        finished = store.create_occurrence(event.event_id, anchor)
        store.set_occurrence_message(finished.occurrence_id, 1234, 555, 777)
        upcoming = store.create_occurrence(
            event.event_id,
            anchor + timedelta(days=7),
        )

        store.retire_event(event.event_id, [upcoming.occurrence_id])

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
            anchor + timedelta(days=10),
        )

        assert [entry.occurrence_id for entry in entries] == [
            finished.occurrence_id
        ]
        assert not entries[0].projected


class TestViewerSignup:
    @staticmethod
    def _entries(store: EventStore, viewer_discord_id: int | None):
        return calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
            viewer_discord_id=viewer_discord_id,
        )

    @staticmethod
    def _occurrence(store: EventStore, **overrides: object):
        event = create_event(store, **overrides)
        return store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )

    def test_marks_the_seat_the_viewer_holds(
        self,
        store: EventStore,
    ) -> None:
        occurrence = self._occurrence(store, category=EventCategory.RAID)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=EventRole.QUICKNESS_DPS,
            flex_roles=(EventRole.QUICKNESS_DPS,),
            waitlisted=False,
        )

        entries = self._entries(store, viewer_discord_id=7)

        # The seat they were given, not the one they asked for first.
        assert [entry.viewer_signup for entry in entries] == [
            ViewerSignup(
                role="Quickness DPS", waitlisted=False, automatic=False
            )
        ]

    def test_marks_a_waitlisted_viewer_without_a_seat(
        self,
        store: EventStore,
    ) -> None:
        occurrence = self._occurrence(store, category=EventCategory.RAID)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )

        entries = self._entries(store, viewer_discord_id=7)

        assert [entry.viewer_signup for entry in entries] == [
            ViewerSignup(role=None, waitlisted=True, automatic=False)
        ]

    def test_role_less_signup_names_no_seat(
        self,
        store: EventStore,
    ) -> None:
        occurrence = self._occurrence(store, category=EventCategory.WVW)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )

        entries = self._entries(store, viewer_discord_id=7)

        assert [entry.viewer_signup for entry in entries] == [
            ViewerSignup(role=None, waitlisted=False, automatic=False)
        ]

    def test_someone_elses_signup_is_not_the_viewers(
        self,
        store: EventStore,
    ) -> None:
        occurrence = self._occurrence(store, category=EventCategory.RAID)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=8,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )

        entries = self._entries(store, viewer_discord_id=7)

        assert [entry.viewer_signup for entry in entries] == [None]
        assert [entry.active_count for entry in entries] == [1]

    def test_no_viewer_marks_nothing(
        self,
        store: EventStore,
    ) -> None:
        occurrence = self._occurrence(store, category=EventCategory.RAID)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )

        entries = self._entries(store, viewer_discord_id=None)

        assert [entry.viewer_signup for entry in entries] == [None]

    def test_projection_without_automatic_sign_up_is_unmarked(
        self,
        store: EventStore,
    ) -> None:
        anchor = datetime(2027, 1, 6, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            category=EventCategory.RAID,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(2,),
        )
        occurrence = store.create_occurrence(event.event_id, anchor)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 1, 17, 0, 0, tzinfo=UTC),
            NOW,
            viewer_discord_id=7,
        )

        # Being on one run's roster says nothing about the next, which nobody
        # can sign up for by hand until it is posted.
        assert [
            (entry.projected, entry.viewer_signup is not None)
            for entry in entries
        ] == [(False, True), (True, False)]


class TestAutomaticViewerSignup:
    ANCHOR = datetime(2027, 1, 6, 20, 0, tzinfo=UTC)

    def _series(self, store: EventStore, category: EventCategory):
        event = create_event(
            store,
            category=category,
            start_time=self.ANCHOR,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(2,),
        )
        store.create_occurrence(event.event_id, self.ANCHOR)
        return event

    @staticmethod
    def _entries(store: EventStore, viewer_discord_id: int | None = 7):
        # The posted anchor run and the two projected after it.
        return calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 1, 24, 0, 0, tzinfo=UTC),
            NOW,
            viewer_discord_id=viewer_discord_id,
        )

    def test_marks_the_projections_it_will_seat_the_viewer_on(
        self,
        store: EventStore,
    ) -> None:
        event = self._series(store, EventCategory.RAID)
        store.set_auto_signup(
            event.event_id,
            7,
            AutoSignupChoice.YES,
            EventRole.ALACRITY_HEAL,
            (),
        )

        entries = self._entries(store)

        automatic = ViewerSignup(
            role="Alacrity Heal", waitlisted=False, automatic=True
        )
        # The posted run holds no signup of theirs - they may have signed out
        # of it - so only the runs still to be seeded are marked.
        assert [
            (entry.projected, entry.viewer_signup) for entry in entries
        ] == [(False, None), (True, automatic), (True, automatic)]

    def test_reads_a_stored_role_as_the_category_will_take_it(
        self,
        store: EventStore,
    ) -> None:
        # A dungeon has no healer seat, so seeding falls back to the first
        # flex role the category does have.
        event = self._series(store, EventCategory.DUNGEON)
        store.set_auto_signup(
            event.event_id,
            7,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (EventRole.QUICKNESS_DPS,),
        )

        projected = [
            entry for entry in self._entries(store) if entry.projected
        ]

        assert {entry.viewer_signup for entry in projected} == {
            ViewerSignup(
                role="Quickness DPS", waitlisted=False, automatic=True
            )
        }

    def test_role_less_series_names_no_role(
        self,
        store: EventStore,
    ) -> None:
        event = self._series(store, EventCategory.WVW)
        store.set_auto_signup(
            event.event_id,
            7,
            AutoSignupChoice.YES,
            None,
            (),
        )

        projected = [
            entry for entry in self._entries(store) if entry.projected
        ]

        assert {entry.viewer_signup for entry in projected} == {
            ViewerSignup(role=None, waitlisted=False, automatic=True)
        }

    def test_role_series_without_a_stored_role_is_unmarked(
        self,
        store: EventStore,
    ) -> None:
        # Seeding skips such a sign-up, so the calendar must not promise it.
        event = self._series(store, EventCategory.RAID)
        store.set_auto_signup(
            event.event_id,
            7,
            AutoSignupChoice.YES,
            None,
            (),
        )

        entries = self._entries(store)

        assert [entry.viewer_signup for entry in entries] == [None] * 3

    @pytest.mark.parametrize(
        "choice",
        [AutoSignupChoice.NO, AutoSignupChoice.NEVER_ASK],
    )
    def test_a_switched_off_choice_is_unmarked(
        self,
        store: EventStore,
        choice: AutoSignupChoice,
    ) -> None:
        event = self._series(store, EventCategory.RAID)
        store.set_auto_signup(event.event_id, 7, choice, EventRole.DPS, ())

        entries = self._entries(store)

        assert [entry.viewer_signup for entry in entries] == [None] * 3

    def test_someone_elses_automatic_sign_up_is_not_the_viewers(
        self,
        store: EventStore,
    ) -> None:
        event = self._series(store, EventCategory.RAID)
        store.set_auto_signup(
            event.event_id,
            8,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        assert [
            entry.viewer_signup for entry in self._entries(store)
        ] == [None] * 3
        assert [
            entry.viewer_signup
            for entry in self._entries(store, viewer_discord_id=None)
        ] == [None] * 3

    def test_only_its_own_series_is_marked(
        self,
        store: EventStore,
    ) -> None:
        mine = self._series(store, EventCategory.RAID)
        self._series(store, EventCategory.RAID)
        store.set_auto_signup(
            mine.event_id,
            7,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        marked = {
            entry.event_id
            for entry in self._entries(store)
            if entry.viewer_signup is not None
        }

        assert marked == {mine.event_id}


class TestProjectedEntries:
    def test_weekly_projection_holds_local_time_across_dst(
        self,
        store: EventStore,
    ) -> None:
        new_york = ZoneInfo("America/New_York")
        # Wednesday 2027-03-10 20:00 EST; the US switches to EDT on
        # 2027-03-14, so the next Wednesday is 20:00 EDT.
        anchor = datetime(2027, 3, 10, 20, 0, tzinfo=new_york)
        event = create_event(
            store,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(2,),
        )
        store.create_occurrence(event.event_id, anchor)

        entries = calendar_entries(
            store,
            new_york,
            datetime(2027, 3, 8, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 22, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert len(entries) == 2
        materialized, projected = entries
        assert not materialized.projected
        assert projected.projected
        assert projected.occurrence_id is None
        assert projected.status == PROJECTED_STATUS
        # Local wall-clock time holds, so the UTC gap shrinks by the
        # skipped DST hour.
        week_seconds = 7 * 24 * 60 * 60
        assert (
            projected.start_epoch - materialized.start_epoch
            == week_seconds - 3600
        )

    def test_projection_lists_its_category_seat_kinds_empty(
        self,
        store: EventStore,
    ) -> None:
        anchor = datetime(2027, 1, 6, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            category=EventCategory.PVP,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(2,),
        )
        store.create_occurrence(event.event_id, anchor)

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 10, 0, 0, tzinfo=UTC),
            datetime(2027, 1, 17, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [entry.projected for entry in entries] == [True]
        assert entries[0].roles == (
            RoleTally("Support", 0),
            RoleTally("DPS", 0),
        )

    def test_monthly_projection_clamps_to_short_months(
        self,
        store: EventStore,
    ) -> None:
        anchor = datetime(2027, 1, 31, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.MONTHLY,
            repeat_days=(31,),
        )
        store.create_occurrence(event.event_id, anchor)

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [entry.start_epoch for entry in entries] == [
            int(datetime(2027, 2, 28, 20, 0, tzinfo=UTC).timestamp())
        ]

    def test_materialized_occurrence_wins_over_projection(
        self,
        store: EventStore,
    ) -> None:
        anchor = datetime(2027, 1, 4, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.create_occurrence(event.event_id, anchor)
        # The scheduler has already materialized the next slot.
        next_slot = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 5, 20, 0, tzinfo=UTC),
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 4, 0, 0, tzinfo=UTC),
            datetime(2027, 1, 7, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [
            (entry.occurrence_id, entry.projected) for entry in entries
        ] == [
            (next_slot.occurrence_id - 1, False),
            (next_slot.occurrence_id, False),
            (None, True),
        ]

    def test_non_repeating_events_are_not_projected(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
            datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert entries == []

    def test_projection_stops_at_the_series_end(
        self,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        anchor = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.DAILY,
            # A date-only end: the run on January 4 still takes place.
            repeat_until=datetime(2027, 1, 4, 23, 59, tzinfo=UTC),
        )
        store.create_occurrence(event.event_id, anchor)

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2027, 1, 2, 0, 0, tzinfo=UTC),
            datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [entry.start_epoch for entry in entries] == [
            int(datetime(2027, 1, day, 20, 0, tzinfo=UTC).timestamp())
            for day in (2, 3, 4)
        ]
        assert all(entry.projected for entry in entries)
        # Stopping at the end is not the step cap running out.
        assert "step cap" not in caplog.text

    def test_daily_event_still_projects_far_beyond_the_anchor(
        self,
        store: EventStore,
    ) -> None:
        # Browsing months ahead leaves range_start far past the newest
        # materialized occurrence. Steps spent fast-forwarding to the window
        # must not exhaust the projection budget, or a daily event would
        # silently vanish from the calendar.
        anchor = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.create_occurrence(event.event_id, anchor)

        entries = calendar_entries(
            store,
            UTC_ZONE,
            datetime(2028, 3, 1, 0, 0, tzinfo=UTC),
            datetime(2028, 3, 8, 0, 0, tzinfo=UTC),
            NOW,
        )

        assert [entry.start_epoch for entry in entries] == [
            int(
                datetime(2028, 3, day, 20, 0, tzinfo=UTC).timestamp()
            )
            for day in range(1, 8)
        ]
        assert all(entry.projected for entry in entries)

    def test_projection_is_bounded_by_step_cap(
        self,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        anchor = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.create_occurrence(event.event_id, anchor)

        # A window further from the anchor than the step cap can walk yields
        # nothing rather than looping unbounded.
        with caplog.at_level("WARNING"):
            entries = calendar_entries(
                store,
                UTC_ZONE,
                datetime(2050, 1, 1, 0, 0, tzinfo=UTC),
                datetime(2050, 2, 1, 0, 0, tzinfo=UTC),
                NOW,
            )

        assert entries == []
        assert PROJECTION_STEP_CAP == 4000
        # An empty month for a series that does recur then is indistinguishable
        # from a genuinely empty one unless the truncation is said out loud.
        assert "Stopping projection at step cap" in caplog.text
        assert str(event.event_id) in caplog.text

    def test_reachable_window_does_not_warn(
        self,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        anchor = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.create_occurrence(event.event_id, anchor)

        with caplog.at_level("WARNING"):
            entries = calendar_entries(
                store,
                UTC_ZONE,
                datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
                datetime(2027, 2, 8, 0, 0, tzinfo=UTC),
                NOW,
            )

        assert entries
        assert "Stopping projection" not in caplog.text

    def test_projection_is_bounded_by_entry_cap(
        self,
        store: EventStore,
    ) -> None:
        anchor = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
        event = create_event(
            store,
            start_time=anchor,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.create_occurrence(event.event_id, anchor)

        # A window wider than a daily repeat's entry budget stops at the cap
        # instead of projecting an unbounded number of entries.
        entries = calendar_entries(
            store,
            UTC_ZONE,
            anchor,
            anchor + timedelta(days=PROJECTION_ENTRY_CAP + 50),
            NOW,
        )

        projected = [entry for entry in entries if entry.projected]
        assert len(projected) == PROJECTION_ENTRY_CAP


class TestPingGroupLabel:
    @pytest.mark.parametrize(
        ("role_name", "label"),
        [
            ("[GW2] Strikes Ping", "Strikes"),
            ("[gw2]  Raid Training  ping", "Raid Training"),
            ("[GW2] Fractals Pings", "Fractals"),
            ("[GW2] Strikes", "Strikes"),
            # Officers can list any role, so one named another way is kept.
            ("Raiders [GW2]", "Raiders [GW2]"),
            ("WvW", "WvW"),
            # Only the whole last word is the suffix.
            ("[GW2] Camping", "Camping"),
            ("Ping", "Ping"),
            ("[GW2]", "[GW2]"),
        ],
    )
    def test_keeps_only_the_group(self, role_name: str, label: str) -> None:
        assert ping_group_label(role_name) == label


VIEWER_ID = 7
STRIKES, RAIDS, WVW = 11, 22, 33


class TestEntryFilter:
    @staticmethod
    def _titles(store: EventStore, entry_filter: EntryFilter) -> list[str]:
        return [
            entry.title
            for entry in calendar_entries(
                store,
                UTC_ZONE,
                datetime(2027, 1, 1, tzinfo=UTC),
                datetime(2027, 1, 15, tzinfo=UTC),
                NOW,
                viewer_discord_id=VIEWER_ID,
                entry_filter=entry_filter,
            )
        ]

    @pytest.fixture
    def filled(self, store: EventStore) -> EventStore:
        """A run per group, one for two groups, and one that pings nobody."""
        for day, (title, roles) in enumerate(
            [
                ("Strike", (STRIKES,)),
                ("Raid", (RAIDS,)),
                ("Both", (STRIKES, RAIDS)),
                ("Quiet", ()),
            ],
            start=1,
        ):
            start = datetime(2027, 1, day, 20, 0, tzinfo=UTC)
            event = create_event(
                store,
                title=title,
                start_time=start,
                ping_role_ids=roles,
            )
            occurrence = store.create_occurrence(event.event_id, start)
            if title in {"Raid", "Quiet"}:
                store.add_signup(
                    occurrence_id=occurrence.occurrence_id,
                    discord_user_id=VIEWER_ID,
                    role=EventRole.DPS,
                    # Waitlisted on one of them, which counts as signed up.
                    assigned_role=EventRole.DPS if title == "Raid" else None,
                    flex_roles=(),
                    waitlisted=title == "Quiet",
                )
        return store

    @pytest.mark.parametrize(
        ("entry_filter", "titles"),
        [
            (EntryFilter(), ["Strike", "Raid", "Both", "Quiet"]),
            (EntryFilter(frozenset({STRIKES})), ["Strike", "Both"]),
            (
                EntryFilter(frozenset({STRIKES, RAIDS})),
                ["Strike", "Raid", "Both"],
            ),
            (EntryFilter(frozenset({WVW})), []),
            (EntryFilter(signed_up_only=True), ["Raid", "Quiet"]),
            (EntryFilter(frozenset({RAIDS}), True), ["Raid"]),
        ],
    )
    def test_shows_only_what_was_asked_for(
        self,
        filled: EventStore,
        entry_filter: EntryFilter,
        titles: list[str],
    ) -> None:
        assert self._titles(filled, entry_filter) == titles

    def test_projected_runs_are_filtered_like_posted_ones(
        self,
        store: EventStore,
    ) -> None:
        start = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
        for title, role_id in (("Strike", STRIKES), ("Raid", RAIDS)):
            event = create_event(
                store,
                title=title,
                start_time=start,
                repeat_frequency=RepeatFrequency.WEEKLY,
                repeat_days=(start.weekday(),),
                ping_role_ids=(role_id,),
            )
            store.create_occurrence(event.event_id, start)
            if title == "Raid":
                store.set_auto_signup(
                    event.event_id,
                    VIEWER_ID,
                    AutoSignupChoice.YES,
                    EventRole.DPS,
                    (),
                )

        assert self._titles(store, EntryFilter(frozenset({STRIKES}))) == [
            "Strike",
            "Strike",
        ]
        # The first run was posted without them, so only the projection their
        # automatic sign-up will seat them on is theirs.
        assert self._titles(store, EntryFilter(signed_up_only=True)) == [
            "Raid"
        ]


class TestEventListPage:
    @staticmethod
    def _page(
        store: EventStore,
        after: ListCursor | None = None,
        loaded: int = 0,
        entry_filter: EntryFilter = EntryFilter(),
    ) -> EventListPage:
        return event_list_page(
            store,
            UTC_ZONE,
            NOW,
            NOW,
            after=after,
            loaded=loaded,
            entry_filter=entry_filter,
        )

    def _whole_list(self, store: EventStore) -> list[list[CalendarEntry]]:
        pages: list[list[CalendarEntry]] = []
        after: ListCursor | None = None
        while True:
            page = self._page(store, after, sum(map(len, pages)))
            pages.append(list(page.entries))
            after = page.next_cursor
            if after is None:
                return pages

    @staticmethod
    def _daily(store: EventStore, count: int, **overrides: object) -> None:
        for _ in range(count):
            start = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
            event = create_event(
                store,
                start_time=start,
                repeat_frequency=RepeatFrequency.DAILY,
                **overrides,
            )
            store.create_occurrence(event.event_id, start)

    def test_pages_cover_a_year_without_gaps_or_repeats(
        self,
        store: EventStore,
    ) -> None:
        # Two runs share every start, and a weekly third shifts them, so page
        # edges fall between runs that only their event id tells apart.
        self._daily(store, 2)
        start = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
        weekly = create_event(
            store,
            start_time=start,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(start.weekday(),),
        )
        store.create_occurrence(weekly.event_id, start)

        pages = self._whole_list(store)

        assert {len(page) for page in pages[:-1]} == {LIST_PAGE_SIZE}
        positions = [
            (entry.start_epoch, entry.event_id)
            for page in pages
            for entry in page
        ]
        assert positions == sorted(set(positions))
        # A year holds 53 of the weekday it starts on.
        assert len(positions) == 2 * LIST_HORIZON.days + 53

    def test_stops_at_the_entry_limit(self, store: EventStore) -> None:
        self._daily(store, 4)

        pages = self._whole_list(store)
        last = pages[-1][-1]
        final = self._page(
            store,
            (pages[-2][-1].start_epoch, pages[-2][-1].event_id),
            LIST_MAX_ENTRIES - LIST_PAGE_SIZE,
        )

        assert sum(map(len, pages)) == LIST_MAX_ENTRIES
        assert final.entries[-1] == last
        assert final.next_cursor is None
        assert final.reached_limit

    def test_a_filter_still_fills_the_page(self, store: EventStore) -> None:
        self._daily(store, 2, ping_role_ids=(RAIDS,))
        start = datetime(2027, 1, 1, 21, 0, tzinfo=UTC)
        weekly = create_event(
            store,
            start_time=start,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(start.weekday(),),
            ping_role_ids=(STRIKES,),
        )
        store.create_occurrence(weekly.event_id, start)

        page = self._page(
            store,
            entry_filter=EntryFilter(frozenset({STRIKES})),
        )

        assert len(page.entries) == LIST_PAGE_SIZE
        assert {entry.event_id for entry in page.entries} == {weekly.event_id}

    def test_a_cancelled_run_does_not_shift_the_next_page(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        runs = [
            store.create_occurrence(
                event.event_id,
                NOW + timedelta(hours=hour),
            )
            for hour in range(LIST_PAGE_SIZE + 5)
        ]
        first = self._page(store)
        store.delete_occurrence(runs[3].occurrence_id)

        second = self._page(store, first.next_cursor, len(first.entries))

        assert [entry.occurrence_id for entry in second.entries] == [
            run.occurrence_id for run in runs[LIST_PAGE_SIZE:]
        ]
        assert second.next_cursor is None
        assert not second.reached_limit

    def test_an_empty_calendar_is_one_empty_page(
        self,
        store: EventStore,
    ) -> None:
        assert self._page(store) == EventListPage((), None, False)
