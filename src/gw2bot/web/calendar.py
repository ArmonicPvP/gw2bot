from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from gw2bot.events.formatting import next_occurrence_start
from gw2bot.events.models import (
    AutoSignup,
    CategoryCapacity,
    Event,
    EventSignup,
    EventStatus,
    RepeatFrequency,
    RosterCounts,
    count_roster,
    normalize_stored_roles,
)
from gw2bot.events.posting import occurrence_status
from gw2bot.events.store import EventStore

LOGGER = logging.getLogger(__name__)

# Status shown for occurrences that only exist as recurrence projections.
PROJECTED_STATUS = "scheduled"

# Hard bound on recurrence steps per event so a corrupt anchor far in the
# past, or a recurrence that fails to advance, cannot spin the loop
# unbounded. Steps spent fast-forwarding a stale anchor up to the requested
# window are cheap and must not count against what the window may emit, so
# this is large enough to walk a daily repeat across several years.
PROJECTION_STEP_CAP = 4000

# Bound on entries projected per event. The API caps a range at 62 days, so
# even a daily repeat cannot legitimately exceed this.
PROJECTION_ENTRY_CAP = 100

# How many events the list view loads at a time.
LIST_PAGE_SIZE = 50

# Where the list view stops: a repeating event has no end of its own, so
# without these the list would never reach its last page.
LIST_HORIZON = timedelta(days=365)
LIST_MAX_ENTRIES = 1000

# How much of the calendar one step towards a full page reads. Well inside
# what PROJECTION_ENTRY_CAP allows a daily repeat, so the cap never drops a
# run from the list.
LIST_WINDOW = timedelta(days=31)

# What an event ping role's name carries besides the group it is for.
_GROUP_PREFIX = re.compile(r"^\s*\[GW2\]\s*", re.IGNORECASE)
_GROUP_SUFFIX = re.compile(r"\s+pings?\s*$", re.IGNORECASE)


def ping_group_label(role_name: str) -> str:
    """The group an event ping role stands for, as the filter names it.

    "[GW2] Strikes Ping" is shown as "Strikes". A role is offered because
    /settings roles event_ping lists it and not because of its name, so one
    named any other way keeps the name it has.
    """
    label = _GROUP_SUFFIX.sub("", _GROUP_PREFIX.sub("", role_name)).strip()
    return label or role_name.strip()


@dataclass(frozen=True, slots=True)
class RoleTally:
    """One kind of seat an event has, and how many of them are taken."""

    label: str
    count: int


def role_tallies(
    capacity: CategoryCapacity,
    counts: RosterCounts,
) -> tuple[RoleTally, ...]:
    """The kinds of seat a category has, each with its seated count.

    Only the seats the category actually has are listed: a dungeon has no
    healer and PvP has no boons, and a "0" beside a seat nobody can take
    reads as one still waiting for somebody. PvP's heal seat is its Support,
    named as the event post names it. A role-less category has none.
    """
    if not capacity.has_roles:
        return ()
    tallies: list[RoleTally] = []
    if capacity.healers:
        label = "Support" if capacity.heals_are_supports else "Healers"
        tallies.append(RoleTally(label, counts.healers))
    if capacity.dps:
        tallies.append(RoleTally("DPS", counts.dps))
    if capacity.quickness:
        tallies.append(RoleTally("Quickness", counts.quickness))
    if capacity.alacrity:
        tallies.append(RoleTally("Alacrity", counts.alacrity))
    return tuple(tallies)


@dataclass(frozen=True, slots=True)
class ViewerSignup:
    """The signed-in member's own place on one run's roster."""

    # The seat they hold, or None while they are waitlisted or when the
    # category has no roles to seat them in. For an automatic sign-up it is the
    # role the sign-up will ask for, which capacity may still flex or waitlist.
    role: str | None
    waitlisted: bool
    # True on a projected run their automatic sign-up will put them on when
    # it is posted, rather than a roster they are already on.
    automatic: bool


def _viewer_signup(
    signups: list[EventSignup],
    viewer_discord_id: int | None,
) -> ViewerSignup | None:
    """The viewer's signup among ``signups``, or None when they have none."""
    if viewer_discord_id is None:
        return None
    for signup in signups:
        if signup.discord_user_id != viewer_discord_id:
            continue
        seat = None if signup.waitlisted else signup.assigned_role
        return ViewerSignup(
            role=None if seat is None else seat.value,
            waitlisted=signup.waitlisted,
            automatic=False,
        )
    return None


def _automatic_viewer_signup(
    event: Event,
    auto: AutoSignup | None,
) -> ViewerSignup | None:
    """What the viewer's automatic sign-up will do to the event's next runs.

    Mirrors what seeding a new run does with it: a sign-up for a category with
    roles but no stored role is skipped there, so it marks nothing here, and a
    stored role the category no longer offers is read as the one it will be
    normalized to.
    """
    if auto is None:
        return None
    capacity = event.capacity
    if not capacity.has_roles:
        return ViewerSignup(role=None, waitlisted=False, automatic=True)
    if auto.role is None:
        return None
    role, _ = normalize_stored_roles(capacity, auto.role, auto.flex_roles)
    return ViewerSignup(role=role.value, waitlisted=False, automatic=True)


@dataclass(frozen=True, slots=True)
class CalendarEntry:
    event_id: int
    occurrence_id: int | None
    title: str
    category: str
    description: str
    requirements: str
    start_epoch: int
    duration_minutes: int
    leader_discord_id: int
    status: str
    projected: bool
    active_count: int
    waitlist_count: int
    # Empty for a role-less category, which the page shows as a headcount
    # alone.
    roles: tuple[RoleTally, ...]
    # None for an uncapped category (General): the page shows a plain headcount
    # rather than a "seated of total" ratio.
    capacity_total: int | None
    # The member asking, when they are on this run's roster - or, on a
    # projection, when their automatic sign-up will put them on it.
    viewer_signup: ViewerSignup | None
    # The roles the event pings, which are the groups the page filters by.
    ping_role_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class EntryFilter:
    """Which of the calendar's entries the reader asked to see."""

    # An event is shown when it pings any of these. Empty shows every event,
    # including the ones that ping nobody.
    ping_role_ids: frozenset[int] = frozenset()
    # Only the runs marked as the reader's: seated, waitlisted, or to be
    # joined by their automatic sign-up.
    signed_up_only: bool = False

    def matches(self, entry: CalendarEntry) -> bool:
        if self.signed_up_only and entry.viewer_signup is None:
            return False
        return not self.ping_role_ids or not self.ping_role_ids.isdisjoint(
            entry.ping_role_ids
        )


NO_FILTER = EntryFilter()


def _projected_entry(
    event: Event,
    start_time: datetime,
    viewer_signup: ViewerSignup | None,
) -> CalendarEntry:
    capacity = event.capacity
    return CalendarEntry(
        event_id=event.event_id,
        occurrence_id=None,
        title=event.title,
        category=event.category.value,
        description=event.description,
        requirements=event.requirements,
        start_epoch=int(start_time.timestamp()),
        duration_minutes=event.duration_minutes,
        leader_discord_id=event.leader_discord_id,
        status=PROJECTED_STATUS,
        projected=True,
        active_count=0,
        waitlist_count=0,
        roles=role_tallies(capacity, count_roster([])),
        capacity_total=capacity.total,
        viewer_signup=viewer_signup,
        ping_role_ids=event.ping_role_ids,
    )


def calendar_entries(
    store: EventStore,
    timezone: ZoneInfo,
    range_start: datetime,
    range_end: datetime,
    now: datetime,
    *,
    viewer_discord_id: int | None = None,
    entry_filter: EntryFilter = NO_FILTER,
) -> list[CalendarEntry]:
    """Every run between the range's edges, posted or projected.

    ``viewer_discord_id`` is the member the calendar is drawn for, whose own
    signups are marked on the runs they are on, and whose automatic sign-ups
    are marked on the projections they will be put on; None marks none.
    ``entry_filter`` leaves out the runs they did not ask for.
    """
    entries: dict[tuple[int, int], CalendarEntry] = {}

    materialized = store.get_occurrences_between(range_start, range_end)
    signups_by_occurrence = store.get_signups_between(range_start, range_end)
    for event, occurrence in materialized:
        signups = signups_by_occurrence.get(occurrence.occurrence_id, [])
        counts = count_roster(signups)
        capacity = event.capacity
        # The stored status counts as well as the clock, the way the bot's own
        # "is this run finished" test does: an occurrence retires early when
        # its message turns out to be gone, and a run deriving its status from
        # the schedule alone would advertise itself as open until its original
        # end time - for good, once a deleted event's kept runs leave the
        # maintenance pass.
        status = (
            EventStatus.OVER
            if occurrence.status is EventStatus.OVER
            else occurrence_status(event, occurrence, signups, now)
        )
        key = (event.event_id, int(occurrence.start_time.timestamp()))
        entries[key] = CalendarEntry(
            event_id=event.event_id,
            occurrence_id=occurrence.occurrence_id,
            title=event.title,
            category=event.category.value,
            description=event.description,
            requirements=event.requirements,
            start_epoch=int(occurrence.start_time.timestamp()),
            duration_minutes=event.duration_minutes,
            leader_discord_id=event.leader_discord_id,
            status=status.value,
            projected=False,
            active_count=counts.active,
            waitlist_count=sum(
                1 for signup in signups if signup.waitlisted
            ),
            roles=role_tallies(capacity, counts),
            capacity_total=capacity.total,
            viewer_signup=_viewer_signup(signups, viewer_discord_id),
            ping_role_ids=event.ping_role_ids,
        )

    projected = 0
    latest_starts = store.get_latest_occurrence_starts()
    auto_signups: dict[int, AutoSignup] = (
        {}
        if viewer_discord_id is None
        else store.get_member_auto_signups(viewer_discord_id)
    )
    for event in store.get_active_events():
        if event.repeat_frequency is RepeatFrequency.NONE:
            continue
        # Project forward from the newest materialized occurrence so the
        # calendar matches exactly what the scheduler will create next.
        cursor = latest_starts.get(event.event_id)
        if cursor is None:
            LOGGER.debug(
                "Skipping projection for event without occurrences; "
                "event_id=%s",
                event.event_id,
            )
            continue
        automatic = _automatic_viewer_signup(
            event,
            auto_signups.get(event.event_id),
        )
        emitted = 0
        for _ in range(PROJECTION_STEP_CAP):
            if emitted >= PROJECTION_ENTRY_CAP:
                LOGGER.warning(
                    "Stopping projection at entry cap; event_id=%s",
                    event.event_id,
                )
                break
            previous = cursor
            cursor = next_occurrence_start(
                event.repeat_frequency,
                event.repeat_days,
                cursor,
                timezone,
            )
            if cursor <= previous:
                LOGGER.warning(
                    "Stopping projection; recurrence did not advance; "
                    "event_id=%s",
                    event.event_id,
                )
                break
            if cursor >= range_end:
                break
            if not event.repeats_through(cursor):
                # The series ends before this run, and every later one is
                # further past the end still.
                break
            # Steps taken to reach a window far ahead of the anchor are not
            # projections; only emitted entries count against the entry cap.
            if cursor < range_start:
                continue
            key = (event.event_id, int(cursor.timestamp()))
            if key in entries:
                continue
            entries[key] = _projected_entry(event, cursor, automatic)
            emitted += 1
            projected += 1
        else:
            # The loop ran out of steps without ever reaching range_end, so the
            # window sits further from the anchor than the cap can walk. The
            # calendar silently shows no occurrence for a series that does
            # recur then, which is indistinguishable from an empty month unless
            # it is said out loud.
            LOGGER.warning(
                "Stopping projection at step cap; window unreachable from the "
                "anchor; event_id=%s",
                event.event_id,
            )

    results = sorted(
        filter(entry_filter.matches, entries.values()),
        key=lambda entry: entry.start_epoch,
    )
    LOGGER.debug(
        "Computed calendar entries; materialized=%s projected=%s "
        "filtered_out=%s total=%s signed_up=%s automatic=%s",
        len(materialized),
        projected,
        len(entries) - len(results),
        len(results),
        sum(1 for entry in results if entry.viewer_signup is not None),
        sum(
            1
            for entry in results
            if entry.viewer_signup is not None
            and entry.viewer_signup.automatic
        ),
    )
    return results


# Where a list page leaves off: the start and event id of its last entry,
# which together name one run and order the list.
ListCursor = tuple[int, int]


@dataclass(frozen=True, slots=True)
class EventListPage:
    """One page of the list view, and whether another follows it."""

    entries: tuple[CalendarEntry, ...]
    # Where the next page picks up, or None on the last one.
    next_cursor: ListCursor | None
    # True when the list stops at LIST_MAX_ENTRIES with events still to come.
    reached_limit: bool


def _list_position(entry: CalendarEntry) -> ListCursor:
    return (entry.start_epoch, entry.event_id)


def event_list_page(
    store: EventStore,
    timezone: ZoneInfo,
    list_start: datetime,
    now: datetime,
    *,
    after: ListCursor | None = None,
    loaded: int = 0,
    viewer_discord_id: int | None = None,
    entry_filter: EntryFilter = NO_FILTER,
) -> EventListPage:
    """The next LIST_PAGE_SIZE matching runs from ``list_start`` on.

    ``after`` is where the page before this one left off and ``loaded`` how
    many runs came before it. A position rather than a count finds the page,
    so a run posted or cancelled while the reader scrolls neither repeats a
    row nor skips one. The calendar is read a window at a time until the page
    is full, so a filter matching few runs still answers with a full page
    rather than whatever happened to fall in the first weeks.
    """
    horizon = list_start + LIST_HORIZON
    size = min(LIST_PAGE_SIZE, LIST_MAX_ENTRIES - loaded)
    window_start = (
        list_start
        if after is None
        else max(list_start, datetime.fromtimestamp(after[0], UTC))
    )
    found: list[CalendarEntry] = []
    windows = 0
    # One more than the page holds says whether another page follows.
    while len(found) <= size and window_start < horizon:
        window_end = min(window_start + LIST_WINDOW, horizon)
        found.extend(
            entry
            for entry in sorted(
                calendar_entries(
                    store,
                    timezone,
                    window_start,
                    window_end,
                    now,
                    viewer_discord_id=viewer_discord_id,
                    entry_filter=entry_filter,
                ),
                key=_list_position,
            )
            if after is None or _list_position(entry) > after
        )
        window_start = window_end
        windows += 1

    entries = tuple(found[:size])
    more = len(found) > size
    reached_limit = more and loaded + size >= LIST_MAX_ENTRIES
    LOGGER.debug(
        "Computed event list page; loaded=%s entries=%s windows=%s more=%s "
        "reached_limit=%s",
        loaded,
        len(entries),
        windows,
        more,
        reached_limit,
    )
    return EventListPage(
        entries=entries,
        next_cursor=(
            _list_position(entries[-1]) if more and not reached_limit else None
        ),
        reached_limit=reached_limit,
    )
