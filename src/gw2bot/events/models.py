from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

EMOJI_QUICKNESS = "<:quickness:1525428594371985459>"
EMOJI_ALACRITY = "<:alacrity:1525428627045351515>"
EMOJI_DPS = "⚔️"
EMOJI_SUPPORT = "🩹"

EMOJI_RAID = "<:raid:1525431773498970172>"
EMOJI_STRIKE = "<:strike:1525431254340866171>"
EMOJI_WVW = "<:wvw:1525431137982353428>"
EMOJI_FRACTAL = "<:fractal:1525431043950116864>"
EMOJI_PVP = "🤺"
EMOJI_DUNGEON = "🏰"
EMOJI_STORY = "📖"
EMOJI_OPEN_WORLD = "🌍"
EMOJI_GENERAL = "📋"


class EventCategory(StrEnum):
    RAID = "Raid"
    STRIKE = "Strike"
    FRACTAL = "Fractal"
    DUNGEON = "Dungeon"
    STORY = "Story"
    WVW = "World vs. World"
    PVP = "Player vs. Player"
    OPEN_WORLD = "Open World"
    GENERAL = "General"


CATEGORY_EMOJI: dict[EventCategory, str] = {
    EventCategory.RAID: EMOJI_RAID,
    EventCategory.STRIKE: EMOJI_STRIKE,
    EventCategory.FRACTAL: EMOJI_FRACTAL,
    EventCategory.DUNGEON: EMOJI_DUNGEON,
    EventCategory.STORY: EMOJI_STORY,
    EventCategory.WVW: EMOJI_WVW,
    EventCategory.PVP: EMOJI_PVP,
    EventCategory.OPEN_WORLD: EMOJI_OPEN_WORLD,
    EventCategory.GENERAL: EMOJI_GENERAL,
}


class EventRole(StrEnum):
    DPS = "Just DPS"
    QUICKNESS_DPS = "Quickness DPS"
    ALACRITY_DPS = "Alacrity DPS"
    QUICKNESS_HEAL = "Quickness Heal"
    ALACRITY_HEAL = "Alacrity Heal"
    # A heal that brings no boon. Only a category with support seats (PvP)
    # offers it: everywhere else a heal seat is a boon seat.
    SUPPORT = "Support"


BOON_HEAL_ROLES = frozenset(
    {EventRole.QUICKNESS_HEAL, EventRole.ALACRITY_HEAL}
)
HEAL_ROLES = BOON_HEAL_ROLES | {EventRole.SUPPORT}
DPS_ROLES = frozenset(
    {EventRole.DPS, EventRole.QUICKNESS_DPS, EventRole.ALACRITY_DPS}
)
QUICKNESS_ROLES = frozenset(
    {EventRole.QUICKNESS_DPS, EventRole.QUICKNESS_HEAL}
)
ALACRITY_ROLES = frozenset({EventRole.ALACRITY_DPS, EventRole.ALACRITY_HEAL})
BOON_DPS_ROLES = frozenset({EventRole.QUICKNESS_DPS, EventRole.ALACRITY_DPS})

ROLE_EMOJI: dict[EventRole, str] = {
    EventRole.DPS: EMOJI_DPS,
    EventRole.QUICKNESS_DPS: EMOJI_QUICKNESS,
    EventRole.ALACRITY_DPS: EMOJI_ALACRITY,
    EventRole.QUICKNESS_HEAL: EMOJI_QUICKNESS,
    EventRole.ALACRITY_HEAL: EMOJI_ALACRITY,
    EventRole.SUPPORT: EMOJI_SUPPORT,
}


# How many roles one event may ping. Kept small on purpose: an event post is an
# announcement, and a post that pings half the server stops being one.
MAX_PING_ROLES = 3

# The largest participant cap a commander may give a headcount event. Zero is
# the other end of the range and means no cap at all.
MAX_PARTICIPANTS_LIMIT = 500


class EventStatus(StrEnum):
    OPEN = "open"
    FULL = "full"
    ONGOING = "ongoing"
    OVER = "over"


STATUS_EMOJI: dict[EventStatus, str] = {
    EventStatus.OPEN: "🟢",
    EventStatus.ONGOING: "🟡",
    EventStatus.FULL: "🔴",
    EventStatus.OVER: "⚫️",
}

STATUS_COLORS: dict[EventStatus, int] = {
    EventStatus.OPEN: 0x2ECC71,
    EventStatus.ONGOING: 0xF1C40F,
    EventStatus.FULL: 0xE74C3C,
    EventStatus.OVER: 0x31373D,
}


class RepeatFrequency(StrEnum):
    NONE = "none"
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


class PreferenceMode(StrEnum):
    ASK = "ask"
    REMEMBER = "remember"
    NEVER_ASK = "never_ask"


class AutoSignupChoice(StrEnum):
    YES = "yes"
    NO = "no"
    NEVER_ASK = "never_ask"


class MenteeStatus(StrEnum):
    # Where a signup stands with the event's one mentee slot. It is not a role:
    # a mentee still holds (or waits for) a seat in whatever role they picked,
    # and this only says whether they co-lead the run on top of it.
    NONE = "none"
    MENTEE = "mentee"
    WAITLISTED = "waitlisted"


@dataclass(frozen=True, slots=True)
class CategoryCapacity:
    # None means the roster never fills: a General event takes everyone, so
    # there is no seat count to compare a headcount against and nobody is ever
    # sent to the waitlist. Role-based categories always carry a number.
    total: int | None
    healers: int | None
    dps: int | None
    quickness: int | None
    alacrity: int | None
    # Minimum composition a roster must hold before it counts as FULL. Seats
    # alone could all be taken while the boons are uncovered (say, a healer
    # plus four plain DPS), so admission holds the last seats for whatever
    # the roster still lacks: a member who can only take a plain seat waits
    # rather than fill the roster up without its boons.
    required_boon_healers: int | None = None
    required_boon_dps: int | None = None
    # How many of the heal seats a Support may take. A Support brings no boon,
    # so only a category that asks nothing of its healer has any: everywhere
    # else this stays zero and the Support role is never offered.
    supports: int = 0

    @property
    def has_roles(self) -> bool:
        return self.healers is not None

    @property
    def has_boons(self) -> bool:
        return bool(self.quickness or self.alacrity)

    @property
    def heals_are_supports(self) -> bool:
        # Every heal seat is a Support seat (PvP): the category asks for no
        # boon healer at all, so its heal seats are named after the Support.
        return bool(self.healers) and self.supports >= (self.healers or 0)


CATEGORY_CAPACITIES: dict[EventCategory, CategoryCapacity] = {
    EventCategory.RAID: CategoryCapacity(
        total=10,
        healers=2,
        dps=8,
        quickness=2,
        alacrity=2,
        required_boon_healers=2,
        required_boon_dps=2,
    ),
    EventCategory.STRIKE: CategoryCapacity(
        total=10,
        healers=2,
        dps=8,
        quickness=2,
        alacrity=2,
        required_boon_healers=2,
        required_boon_dps=2,
    ),
    EventCategory.FRACTAL: CategoryCapacity(
        total=5,
        healers=1,
        dps=4,
        quickness=1,
        alacrity=1,
        required_boon_healers=1,
        required_boon_dps=1,
    ),
    EventCategory.DUNGEON: CategoryCapacity(
        total=5,
        healers=0,
        dps=5,
        quickness=1,
        alacrity=1,
        required_boon_healers=0,
        required_boon_dps=2,
    ),
    # Story runs are a five-member party like a dungeon, but with no roles or
    # boons to cover: a plain headcount, the WvW shape at a party's size.
    EventCategory.STORY: CategoryCapacity(5, None, None, None, None),
    EventCategory.WVW: CategoryCapacity(50, None, None, None, None),
    # A PvP team is five: four DPS and one Support. There are no boons to
    # cover, so the heal seat is a Support seat and the boon roles never fit.
    EventCategory.PVP: CategoryCapacity(
        total=5,
        healers=1,
        dps=4,
        quickness=0,
        alacrity=0,
        required_boon_healers=0,
        required_boon_dps=0,
        supports=1,
    ),
    # Open world squads are the same shape as WvW: a plain 50-seat headcount
    # with no role or boon requirements.
    EventCategory.OPEN_WORLD: CategoryCapacity(50, None, None, None, None),
    # General events are the WvW shape without the headcount: one participants
    # list, no roles, no boons, and no cap, so every signup is seated.
    EventCategory.GENERAL: CategoryCapacity(None, None, None, None, None),
}


@dataclass(frozen=True, slots=True)
class Event:
    event_id: int
    category: EventCategory
    title: str
    description: str
    channel_id: int
    leader_discord_id: int
    start_time: datetime
    duration_minutes: int
    repeat_frequency: RepeatFrequency
    repeat_days: tuple[int, ...]
    cancelled: bool = False
    # For a repeating event, delete the previous occurrence's post (and its
    # thread) once the next occurrence is posted, so the channel keeps only the
    # current event. Ignored when the event does not repeat.
    delete_previous_on_repeat: bool = False
    # Roles mentioned above the embed when an occurrence is posted, announcing
    # the run to whoever opted into that role. Reminders never use them: those
    # are addressed to the members actually on the roster.
    ping_role_ids: tuple[int, ...] = ()
    # What a member needs before signing up, shown as its own section of the
    # post. Optional: an empty string means the event has none.
    requirements: str = ""
    # Whether the leader is looking for a mentee: a member training to command
    # who co-leads the run. Only then are members asked about it after signing
    # up, and only then does the post show the slot.
    mentee_enabled: bool = False
    # The commander's own cap on a headcount event's roster, in place of the
    # category's squad size: zero lifts the cap altogether. None keeps the
    # category's own, which is what every event created before the cap
    # existed reads as. A role-based squad is fixed by its composition, so
    # only a category with no roles ever honours one.
    max_participants: int | None = None
    # The last moment a repeating series may start a run, in UTC. A run that
    # starts at exactly this moment still happens; None repeats forever. Always
    # None for an event that does not repeat.
    repeat_until: datetime | None = None

    @property
    def capacity(self) -> CategoryCapacity:
        capacity = CATEGORY_CAPACITIES[self.category]
        if self.max_participants is None or capacity.has_roles:
            return capacity
        return replace(capacity, total=self.max_participants or None)

    def repeats_through(self, start: datetime) -> bool:
        """Whether the series goes on to run an occurrence starting at start.

        Only asked of a run after the first: the first is the event itself, and
        exists whatever the end says.
        """
        if self.repeat_frequency is RepeatFrequency.NONE:
            return False
        return self.repeat_until is None or start <= self.repeat_until


@dataclass(frozen=True, slots=True)
class EventOccurrence:
    occurrence_id: int
    event_id: int
    start_time: datetime
    message_id: int | None
    thread_id: int | None
    status: EventStatus
    # The channel the message was posted to. An event's channel can change after
    # the fact, and occurrences that were not re-posted (finished ones, or a
    # re-post that failed) keep living where they were sent, so the message must
    # be resolved through this rather than the event's current channel. None
    # until the occurrence is posted.
    channel_id: int | None = None
    # Set when the public message failed to refresh so the scheduler retries
    # even if the computed status still matches the stored one.
    needs_refresh: bool = False
    # The announcement that pinged this occurrence's roles from outside the
    # forum post it was sent into. Held so deleting, moving or cancelling the
    # occurrence takes the announcement with it rather than leaving one that
    # links to a message that is gone. None for an occurrence posted to a
    # channel, and for one whose announcement was refused.
    ping_channel_id: int | None = None
    ping_message_id: int | None = None
    # The roles that announcement mentioned when it was delivered. A later
    # correction reuses these rather than the event's current pick: a message
    # edit notifies nobody, so re-rendering would claim roles that were never
    # alerted.
    ping_role_ids: tuple[int, ...] = ()
    # Announcements from earlier posts of this occurrence whose removal Discord
    # refused, as (channel_id, message_id) pairs. Retried by every maintenance
    # pass until they are gone, because a channel move has already claimed the
    # pair above. More than one is owed when an occurrence is moved again
    # before an earlier removal succeeds - a permission the bot has lost in the
    # ping channel refuses every attempt, so keeping only the newest would
    # strand the rest for good.
    stale_ping_messages: tuple[tuple[int, int], ...] = ()


# "Edit my signup" rate limit: a token bucket per signup row. A member can
# spend up to three edits back to back; spent tokens return continuously at
# one per three hours. The bucket lives on the signup, so it resets when the
# member signs out and rejoins - which also costs them their queue position,
# a steeper price than waiting for the refill.
SIGNUP_EDIT_TOKEN_CAPACITY = 3.0
SIGNUP_EDIT_REFILL_SECONDS = 3 * 60 * 60


@dataclass(frozen=True, slots=True)
class EventSignup:
    occurrence_id: int
    discord_user_id: int
    role: EventRole | None
    assigned_role: EventRole | None
    flex_roles: tuple[EventRole, ...]
    signed_up_at: datetime
    waitlisted: bool
    edit_tokens: float = SIGNUP_EDIT_TOKEN_CAPACITY
    edit_tokens_updated_at: datetime | None = None
    # The member's claim on the mentee slot, and when they made it. The time
    # orders the mentee waitlist, which is first come, first served on its
    # own terms rather than by sign-up time. Only ever set by the member
    # answering the question themselves: an automatic sign-up seeds a fresh
    # row, so it can never carry one over.
    mentee: MenteeStatus = MenteeStatus.NONE
    mentee_requested_at: datetime | None = None
    # A fill only takes a seat nobody else wants: any member who signs up
    # normally outranks every fill, so a fill is moved to the waitlist when
    # that member needs their seat and no other seat fits the fill's roles.
    # Among fills, seats still go first come, first served.
    fill: bool = False


@dataclass(frozen=True, slots=True)
class EventRunParticipant:
    """One member on a finished run's roster, as it stood when it ended."""

    discord_user_id: int
    waitlisted: bool
    mentee: MenteeStatus


@dataclass(frozen=True, slots=True)
class EventRun:
    """One finished run of an event, as the run history recorded it.

    A copy taken when the run ended rather than a view of the event, so an
    event edited, retired or deleted since still reads as it was run. The
    category is kept as the text it was stored as, so a category a later
    release renames cannot make the history unreadable. Times are epoch
    seconds, and ``ended_at`` is the scheduled end.
    """

    run_id: int
    occurrence_id: int
    event_id: int
    # When the event row was created. SQLite hands a deleted event's id to
    # the next one, so the id is only an event's identity paired with this.
    event_created_at: str
    category: str
    title: str
    leader_discord_id: int
    requirements: str
    mentee_enabled: bool
    started_at: float
    ended_at: float
    duration_minutes: int
    participants: tuple[EventRunParticipant, ...] = ()


class SnapshotKind(StrEnum):
    EDIT = "edit"
    DELETE = "delete"


# How long `/event restore` can still undo a change.
SNAPSHOT_RETENTION = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class SnapshotRun:
    """A run a deletion took down, as its snapshot keeps it."""

    start_time: datetime
    signups: int


@dataclass(frozen=True, slots=True)
class EventSnapshot:
    """The one change to an event that `/event restore` can still undo.

    ``event`` is the event as it stood before the change. For a deletion,
    ``removed_runs`` are the runs it took down, earliest first.
    """

    kind: SnapshotKind
    taken_at: datetime
    event: Event
    removed_runs: tuple[SnapshotRun, ...] = ()

    def restorable_runs(self, now: datetime) -> tuple[SnapshotRun, ...]:
        """The removed runs that would still be live if put back now."""
        duration = timedelta(minutes=self.event.duration_minutes)
        return tuple(
            run for run in self.removed_runs if run.start_time + duration > now
        )

    def can_restore(self, now: datetime) -> bool:
        """Whether putting a deleted event back now leaves it a run to post.

        A repeating event always has one, because its next run is seeded when
        every run it lost has finished. A one-off event only has the run it
        lost, and once that is over there is nothing to bring back.
        """
        return self.event.repeat_frequency is not RepeatFrequency.NONE or bool(
            self.restorable_runs(now)
        )


@dataclass(frozen=True, slots=True)
class RestoredEvent:
    """A deleted event put back with the runs it got back, none yet posted.

    ``dropped`` counts the runs the deletion removed that finished while the
    event was gone, which are left out.
    """

    event: Event
    occurrences: tuple[EventOccurrence, ...]
    dropped: int


def _mentee_queue_key(signup: EventSignup) -> tuple[datetime, int]:
    # A claim always records when it was made; the sign-up time only stands in
    # for a row written some other way, so the order stays total either way.
    requested_at = (
        signup.mentee_requested_at
        if signup.mentee_requested_at is not None
        else signup.signed_up_at
    )
    return requested_at, signup.discord_user_id


def settle_mentee(signups: Sequence[EventSignup]) -> dict[int, MenteeStatus]:
    """The mentee status every member who asked for the slot should hold.

    There is one slot, and it is held by a member with a seat on the roster:
    somebody on the waitlist is not coming unless a seat frees, so they cannot
    co-lead. A seated mentee keeps the slot for as long as they keep their
    seat, even when somebody who asked before them is promoted off the
    waitlist later - the same as a seated member is never unseated to make
    room. When nobody seated holds it, it goes to the seated member who asked
    first, and everyone else who asked waits in the order they asked.

    Returns an entry for each member who asked, and none for anybody else.
    """
    requesters = sorted(
        (
            signup
            for signup in signups
            if signup.mentee is not MenteeStatus.NONE
        ),
        key=_mentee_queue_key,
    )
    holder = next(
        (
            signup
            for signup in requesters
            if signup.mentee is MenteeStatus.MENTEE and not signup.waitlisted
        ),
        None,
    )
    if holder is None:
        holder = next(
            (signup for signup in requesters if not signup.waitlisted),
            None,
        )
    holder_id = holder.discord_user_id if holder is not None else None
    return {
        signup.discord_user_id: (
            MenteeStatus.MENTEE
            if signup.discord_user_id == holder_id
            else MenteeStatus.WAITLISTED
        )
        for signup in requesters
    }


def mentee_holder(signups: Sequence[EventSignup]) -> EventSignup | None:
    """The member holding the mentee slot, if anybody does."""
    return next(
        (
            signup
            for signup in sorted(signups, key=_mentee_queue_key)
            if signup.mentee is MenteeStatus.MENTEE
        ),
        None,
    )


def mentee_waitlist(signups: Sequence[EventSignup]) -> list[EventSignup]:
    """The members waiting for the mentee slot, in the order they asked."""
    return sorted(
        (
            signup
            for signup in signups
            if signup.mentee is MenteeStatus.WAITLISTED
        ),
        key=_mentee_queue_key,
    )


def available_edit_tokens(signup: EventSignup, now: datetime) -> float:
    if signup.edit_tokens_updated_at is None:
        return SIGNUP_EDIT_TOKEN_CAPACITY
    elapsed = max(
        0.0,
        (now - signup.edit_tokens_updated_at).total_seconds(),
    )
    return min(
        SIGNUP_EDIT_TOKEN_CAPACITY,
        signup.edit_tokens + elapsed / SIGNUP_EDIT_REFILL_SECONDS,
    )


# Reminders ping an occurrence's seated members in its thread (or the forum post
# it was sent into) as the start approaches: an hour ahead, a quarter of an hour
# ahead, and as it begins. Ordered from the earliest to the latest, so the last
# one that has come due is always the most imminent.
REMINDER_OFFSETS: tuple[timedelta, ...] = (
    timedelta(hours=1),
    timedelta(minutes=15),
    timedelta(0),
)

# How long after its moment a reminder may still be delivered. The bot can be
# down (or Discord unreachable) across a reminder's moment, and a ping that
# announces an event which actually started half an hour ago is noise rather
# than a reminder, so a lapsed one is recorded as handled and never sent. It
# also bounds retries: a reminder whose delivery keeps failing is retried each
# maintenance pass only until it leaves this window.
REMINDER_GRACE = timedelta(minutes=10)


def reminder_offset_minutes(offset: timedelta) -> int:
    # Reminders are recorded by their offset in whole minutes, which is what the
    # store keys them on; every configured offset is a whole number of minutes.
    return int(offset.total_seconds() // 60)


@dataclass(frozen=True, slots=True)
class SignupPreference:
    event_id: int
    discord_user_id: int
    role: EventRole | None
    flex_roles: tuple[EventRole, ...]
    mode: PreferenceMode


@dataclass(frozen=True, slots=True)
class AutoSignup:
    event_id: int
    discord_user_id: int
    choice: AutoSignupChoice
    role: EventRole | None
    flex_roles: tuple[EventRole, ...]


@dataclass(frozen=True, slots=True)
class RosterCounts:
    active: int
    healers: int
    dps: int
    quickness: int
    alacrity: int
    boon_healers: int
    boon_dps: int
    supports: int


def count_roster(signups: list[EventSignup]) -> RosterCounts:
    active = [signup for signup in signups if not signup.waitlisted]
    assigned = [
        signup.assigned_role
        for signup in active
        if signup.assigned_role is not None
    ]
    return RosterCounts(
        active=len(active),
        healers=sum(1 for role in assigned if role in HEAL_ROLES),
        dps=sum(1 for role in assigned if role in DPS_ROLES),
        quickness=sum(1 for role in assigned if role in QUICKNESS_ROLES),
        alacrity=sum(1 for role in assigned if role in ALACRITY_ROLES),
        boon_healers=sum(1 for role in assigned if role in BOON_HEAL_ROLES),
        boon_dps=sum(1 for role in assigned if role in BOON_DPS_ROLES),
        supports=sum(1 for role in assigned if role is EventRole.SUPPORT),
    )


def role_fits(
    capacity: CategoryCapacity,
    counts: RosterCounts,
    role: EventRole,
) -> bool:
    if not capacity.has_roles:
        return False
    healers = capacity.healers or 0
    dps = capacity.dps or 0
    quickness = capacity.quickness or 0
    alacrity = capacity.alacrity or 0
    if role in HEAL_ROLES and counts.healers >= healers:
        return False
    if role in DPS_ROLES and counts.dps >= dps:
        return False
    if role in QUICKNESS_ROLES and counts.quickness >= quickness:
        return False
    if role in ALACRITY_ROLES and counts.alacrity >= alacrity:
        return False
    if role is EventRole.SUPPORT and counts.supports >= capacity.supports:
        return False
    return True


# Flex placement prefers scarcer seats: a flexer parked on plain DPS while a
# boon or heal seat sits open makes the roster look emptier than it is, and
# placement never affects who can be admitted later (feasibility depends only
# on each member's acceptable role set), so specialised seats are filled
# first at no cost. Ties inside a tier fall back to enum declaration order so
# the choice is deterministic.
_FLEX_TIER: dict[EventRole, int] = {
    EventRole.QUICKNESS_HEAL: 0,
    EventRole.ALACRITY_HEAL: 0,
    EventRole.SUPPORT: 0,
    EventRole.QUICKNESS_DPS: 1,
    EventRole.ALACRITY_DPS: 1,
    EventRole.DPS: 2,
}

_CANONICAL_INDEX: dict[EventRole, int] = {
    role: index for index, role in enumerate(EventRole)
}


def preferred_role_order(
    role: EventRole,
    flex_roles: tuple[EventRole, ...],
) -> tuple[EventRole, ...]:
    # Flex roles are an unordered set: Discord's multi-select does not
    # reliably preserve the order the user clicked, so only the primary role
    # outranks them and the rest sort by scarcity tier.
    flexes = sorted(
        set(flex_roles) - {role},
        key=lambda flex: (_FLEX_TIER[flex], _CANONICAL_INDEX[flex]),
    )
    return (role, *flexes)


@dataclass(frozen=True, slots=True)
class RosterCandidate:
    discord_user_id: int
    preferences: tuple[EventRole, ...]


@dataclass(frozen=True, slots=True)
class RosterAssignment:
    discord_user_id: int
    role: EventRole | None
    assigned_role: EventRole | None
    waitlisted: bool
    # None leaves the stored flex roles unchanged; category rebalancing passes
    # a tuple because it also normalizes preferences for the new capacity.
    flex_roles: tuple[EventRole, ...] | None = None


@dataclass(frozen=True, slots=True)
class RoleChange:
    discord_user_id: int
    old_role: EventRole
    new_role: EventRole


@dataclass(frozen=True, slots=True)
class RosterUpdate:
    reassigned: tuple[RoleChange, ...] = ()
    promoted: tuple[EventSignup, ...] = ()
    # Members who moved up from the mentee waitlist into the mentee slot. The
    # store hands the slot on inside the same write that frees it, so this is
    # read off the roster before and after a change rather than decided here.
    mentee_promoted: tuple[EventSignup, ...] = ()
    # Fills moved from a seat to the waitlist to make room for a member who
    # signed up normally.
    demoted: tuple[EventSignup, ...] = ()

    @property
    def has_changes(self) -> bool:
        return bool(
            self.reassigned
            or self.promoted
            or self.mentee_promoted
            or self.demoted
        )


def _composition_gap(
    capacity: CategoryCapacity,
    healers: int,
    dps: int,
    quickness: int,
    alacrity: int,
    supports: int,
) -> int:
    # The required seats a seated roster leaves uncovered once its open seats
    # are filled as well as they can be: a heal seat by a Support or a boon
    # healer, a DPS seat by a boon DPS while the minimum is unmet, and every
    # boon filler needing a quickness or alacrity seat still open. A boon
    # healer covers a missing boon healer and an empty heal seat at once, so
    # every count of them is tried rather than one guessed.
    boon_healers = healers - supports
    boon_dps = quickness + alacrity - boon_healers
    open_heals = (capacity.healers or 0) - healers
    open_dps = (capacity.dps or 0) - dps
    open_supports = capacity.supports - supports
    open_boons = (
        (capacity.quickness or 0)
        - quickness
        + (capacity.alacrity or 0)
        - alacrity
    )
    missing_boon_healers = max(
        0, (capacity.required_boon_healers or 0) - boon_healers
    )
    missing_boon_dps = max(0, (capacity.required_boon_dps or 0) - boon_dps)
    gaps: list[int] = []
    for added_boon_healers in range(min(open_heals, open_boons) + 1):
        added_boon_dps = min(
            open_dps,
            missing_boon_dps,
            open_boons - added_boon_healers,
        )
        gaps.append(
            max(0, missing_boon_healers - added_boon_healers)
            + missing_boon_dps
            - added_boon_dps
            + max(0, open_heals - open_supports - added_boon_healers)
        )
    return min(gaps)


def roster_shortfall(
    capacity: CategoryCapacity,
    acceptable: Sequence[tuple[EventRole, ...]],
) -> int | None:
    """How far the best seating of these members leaves the roster short.

    None when they cannot all be seated in one of their acceptable roles.
    Otherwise the fewest required seats left uncovered across every way of
    seating them and filling the seats still open: boon healers and boon DPS
    short of the category's minimum, and heal seats nobody could take. Zero
    means the roster can still fill up to FULL.

    The quickness, alacrity and support caps cross-cut the healer/DPS split
    (a quickness seat can be QDPS or QHEAL), so this is a search rather than
    simple counting. Members are assigned depth-first in order; each count
    state is solved once, which bounds the search by the tiny number of
    distinct (index, healers, quickness, alacrity, supports) states rather
    than the number of role combinations.
    """
    if not capacity.has_roles:
        if capacity.total is not None and len(acceptable) > capacity.total:
            return None
        return 0
    healer_cap = capacity.healers or 0
    dps_cap = capacity.dps or 0
    quickness_cap = capacity.quickness or 0
    alacrity_cap = capacity.alacrity or 0
    support_cap = capacity.supports
    solved: dict[tuple[int, int, int, int, int], int | None] = {}

    def search(
        index: int,
        healers: int,
        dps: int,
        quickness: int,
        alacrity: int,
        supports: int,
    ) -> int | None:
        if index == len(acceptable):
            return _composition_gap(
                capacity, healers, dps, quickness, alacrity, supports
            )
        # dps is implied by (index, healers): every role occupies exactly one
        # of the healer/DPS groups, so it stays out of the memo key.
        key = (index, healers, quickness, alacrity, supports)
        if key in solved:
            return solved[key]
        best: int | None = None
        for role in acceptable[index]:
            next_healers = healers + (role in HEAL_ROLES)
            next_dps = dps + (role in DPS_ROLES)
            next_quickness = quickness + (role in QUICKNESS_ROLES)
            next_alacrity = alacrity + (role in ALACRITY_ROLES)
            next_supports = supports + (role is EventRole.SUPPORT)
            if (
                next_healers > healer_cap
                or next_dps > dps_cap
                or next_quickness > quickness_cap
                or next_alacrity > alacrity_cap
                or next_supports > support_cap
            ):
                continue
            gap = search(
                index + 1,
                next_healers,
                next_dps,
                next_quickness,
                next_alacrity,
                next_supports,
            )
            if gap is not None and (best is None or gap < best):
                best = gap
                if best == 0:
                    break
        solved[key] = best
        return best

    return search(0, 0, 0, 0, 0, 0)


def roster_admits(
    capacity: CategoryCapacity,
    seated: Sequence[tuple[EventRole, ...]],
    newcomer: tuple[EventRole, ...],
) -> bool:
    """Whether a newcomer can take a seat beside the members already seated.

    Everyone must still fit in one of their acceptable roles, and the
    newcomer must not leave the roster any further short of its required
    composition. The last seats are held for the boons and heals a roster
    still lacks, so a member who could only take a plain seat waits rather
    than fill the roster up without them. Seated members keep their full
    acceptable sets, so they may be flexed aside to make the room.

    Judged against the seated roster's own shortfall rather than zero, so a
    roster that is short already - seated before its last seats were held -
    still takes a member who leaves it no worse.
    """
    before = roster_shortfall(capacity, seated)
    after = roster_shortfall(capacity, [*seated, newcomer])
    return before is not None and after is not None and after <= before


def solve_roster(
    capacity: CategoryCapacity,
    candidates: Sequence[RosterCandidate],
) -> dict[int, EventRole] | None:
    """Assign every candidate a role, favouring the earliest signups.

    Candidates must already be in sign-up order. Each in turn is fixed to the
    first of their preferences that still lets everyone after them be seated
    somehow, with the required composition as reachable as it can be, so an
    earlier signup only gets flexed off a preferred role when keeping it
    would force a later member out entirely or leave a boon or heal seat the
    roster needs with nobody to take it. Returns None when no complete
    assignment exists.
    """
    if not capacity.has_roles:
        raise ValueError("solve_roster requires a role-based capacity")
    acceptable = [candidate.preferences for candidate in candidates]
    target = roster_shortfall(capacity, acceptable)
    if target is None:
        return None
    assignment: dict[int, EventRole] = {}
    fixed: list[tuple[EventRole, ...]] = []
    for index, candidate in enumerate(candidates):
        for preference in candidate.preferences:
            trial = [*fixed, (preference,), *acceptable[index + 1 :]]
            if roster_shortfall(capacity, trial) == target:
                assignment[candidate.discord_user_id] = preference
                fixed.append((preference,))
                break
    return assignment


def seated_candidates(
    signups: Sequence[EventSignup],
) -> list[RosterCandidate]:
    # The user id tiebreak keeps FCFS priority deterministic when two members
    # share a signed_up_at timestamp. Fills come after everyone else, so the
    # solve never flexes a member off their preferred role to suit a fill.
    seated = sorted(
        (signup for signup in signups if not signup.waitlisted),
        key=lambda signup: (
            signup.fill,
            signup.signed_up_at,
            signup.discord_user_id,
        ),
    )
    return [_candidate(signup) for signup in seated]


def _candidate(signup: EventSignup) -> RosterCandidate:
    if signup.role is None:
        # A seated signup without a role only occurs in corrupt or legacy
        # data (e.g. a category change that was never rebalanced). Treat
        # it as rigid DPS so it still occupies capacity.
        preferences: tuple[EventRole, ...] = (EventRole.DPS,)
    else:
        preferences = preferred_role_order(signup.role, signup.flex_roles)
    return RosterCandidate(
        discord_user_id=signup.discord_user_id,
        preferences=preferences,
    )


def regular_signups(signups: Sequence[EventSignup]) -> list[EventSignup]:
    """The signups that are not fills: the ones a fill never outranks."""
    return [signup for signup in signups if not signup.fill]


def settle_roster(
    capacity: CategoryCapacity,
    signups: Sequence[EventSignup],
) -> list[EventSignup] | None:
    """Seat a roster with fills ranked below every other member.

    ``signups`` must be in priority order: the store's sign-up order, with a
    newcomer not yet stored appended last. Returns them in the same order
    with ``waitlisted`` and ``assigned_role`` settled, or None when the
    members already seated cannot all be seated together, which only corrupt
    data produces; nothing should then be changed.

    Members who are not fills are seated first and keep their seats, as they
    always have: the waitlist is swept in order and each member who fits
    beside them is admitted. Fills are seated only into what is left. A
    seated fill keeps their seat while it still fits - flexed to another of
    their roles if need be - and is moved to the waitlist when it does not.
    Waitlisted fills are then admitted in order into whatever remains. The
    final solve gives every seated member the best role their place in that
    order allows.
    """
    regular = [signup for signup in signups if not signup.fill]
    fills = [signup for signup in signups if signup.fill]
    if not capacity.has_roles:
        seats = capacity.total
        seated = [signup for signup in regular if not signup.waitlisted]
        for signup in [
            *(signup for signup in regular if signup.waitlisted),
            *(signup for signup in fills if not signup.waitlisted),
            *(signup for signup in fills if signup.waitlisted),
        ]:
            if seats is None or len(seated) < seats:
                seated.append(signup)
        kept = {signup.discord_user_id for signup in seated}
        return [
            replace(
                signup,
                assigned_role=None,
                waitlisted=signup.discord_user_id not in kept,
            )
            for signup in signups
        ]
    seated = [signup for signup in regular if not signup.waitlisted]
    pool = [_candidate(signup).preferences for signup in seated]
    if roster_shortfall(capacity, pool) is None:
        return None

    def admit(signup: EventSignup) -> None:
        preferences = _candidate(signup).preferences
        if roster_admits(capacity, pool, preferences):
            pool.append(preferences)
            seated.append(signup)

    for signup in regular:
        # A role-less signup cannot hold a seat in a role-based roster, so it
        # stays waitlisted.
        if signup.waitlisted and signup.role is not None:
            admit(signup)
    for signup in fills:
        if not signup.waitlisted:
            admit(signup)
    for signup in fills:
        if signup.waitlisted and signup.role is not None:
            admit(signup)
    solution = solve_roster(
        capacity,
        [_candidate(signup) for signup in seated],
    )
    if solution is None:
        # Unreachable: every admission above kept the seated set feasible.
        return None
    return [
        replace(
            signup,
            assigned_role=solution.get(signup.discord_user_id),
            waitlisted=signup.discord_user_id not in solution,
        )
        for signup in signups
    ]


def can_admit(
    capacity: CategoryCapacity,
    signups: Sequence[EventSignup],
    role: EventRole,
    flex_roles: tuple[EventRole, ...],
) -> bool:
    """Whether a new signup fits, allowing seated flexers to be reassigned.

    Seated members are never unseated: they keep their full acceptable sets,
    so a feasible solution seats all of them plus the newcomer. Feasibility
    only depends on membership, so the newcomer's position in the list does
    not matter. A seat the roster's missing boons or heals still need is not
    open to a newcomer who cannot cover them; see roster_admits.
    """
    if not capacity.has_roles:
        return not is_roster_full(capacity, list(signups))
    acceptable = [
        candidate.preferences for candidate in seated_candidates(signups)
    ]
    return roster_admits(
        capacity,
        acceptable,
        preferred_role_order(role, flex_roles),
    )


def fitting_roles(
    capacity: CategoryCapacity,
    signups: list[EventSignup],
) -> list[EventRole]:
    # A role fits when a rigid signup for it could be admitted, counting the
    # seated flexers' ability to move aside — so a boon seat held by someone
    # who can flex elsewhere does not read as full, while plain DPS does once
    # the DPS seats left are the ones the boons still need.
    if not capacity.has_roles:
        return []
    acceptable = [
        candidate.preferences for candidate in seated_candidates(signups)
    ]
    return [
        role
        for role in EventRole
        if roster_admits(capacity, acceptable, (role,))
    ]


def supported_roles(capacity: CategoryCapacity) -> frozenset[EventRole]:
    """Return roles that can ever fit this category's composition."""
    return frozenset(fitting_roles(capacity, []))


def normalize_stored_roles(
    capacity: CategoryCapacity,
    role: EventRole,
    flex_roles: tuple[EventRole, ...],
) -> tuple[EventRole, tuple[EventRole, ...]]:
    """Adapt stored preferences after an event category changes."""
    supported = supported_roles(capacity)
    preferences = tuple(
        preference
        for preference in preferred_role_order(role, flex_roles)
        if preference in supported
    )
    if not preferences:
        fallback = (
            EventRole.DPS
            if EventRole.DPS in supported
            else next(iter(supported))
        )
        return fallback, ()
    return preferences[0], preferences[1:]


def is_roster_full(
    capacity: CategoryCapacity,
    signups: list[EventSignup],
) -> bool:
    # FULL means "seats taken AND the composition is covered". Admission holds
    # the last seats for the composition, so a roster seated since then has
    # it whenever every seat is taken; one seated before could occupy every
    # seat without it (a healer plus four plain DPS leaves a boon uncovered),
    # and such an event should keep reading as open rather than done.
    counts = count_roster(signups)
    if not capacity.has_roles:
        # An uncapped roster is never full, so its status stays OPEN until the
        # occurrence starts.
        return capacity.total is not None and counts.active >= capacity.total
    return (
        counts.healers >= (capacity.healers or 0)
        and counts.dps >= (capacity.dps or 0)
        and counts.boon_healers >= (capacity.required_boon_healers or 0)
        and counts.boon_dps >= (capacity.required_boon_dps or 0)
    )


def rebalance_signups(
    capacity: CategoryCapacity,
    signups: list[EventSignup],
) -> list[EventSignup]:
    """Re-seat a roster against a category's capacity.

    A signup's assigned_role and waitlisted flag only mean anything relative to
    the capacity it was seated against, so changing an event's category
    invalidates every stored assignment. The worst case is a role-less category
    (Story, WvW, Open World, General), whose signups carry no assigned_role at
    all: a role-based capacity reads that roster as zero healers and zero DPS
    and keeps admitting on top of it, so the roster overfills and the embed
    shows seats nobody holds.

    Signups are re-seated in sign-up order, so seats stay first come, first
    served. Each is offered its own role and flex roles, widened with a plain
    DPS fallback so one that no longer fits any declared role still keeps a
    seat when a DPS slot is left that the new category's boons do not need;
    it is waitlisted only when even that fails.
    A signup carried over from a role-less category has no stored role, so it
    starts from that same DPS fallback, and the role is materialised because
    waitlist promotion skips a role-less signup. Admitted members may be
    reassigned among their acceptable roles by the final solve, exactly as
    during normal signups.

    Moving *to* a role-less category clears the assignments instead: seats there
    are plain headcount, and an uncapped one (General) also seats every
    waitlisted member, because there is no cap left to hold them back.
    """
    if not capacity.has_roles:
        # Fills are seated after everyone else, into whatever is left.
        reseated_by_user: dict[int, EventSignup] = {}
        active = 0
        for signup in [*regular_signups(signups), *(
            signup for signup in signups if signup.fill
        )]:
            waitlisted = capacity.total is not None and active >= capacity.total
            reseated_by_user[signup.discord_user_id] = replace(
                signup,
                assigned_role=None,
                waitlisted=waitlisted,
            )
            active += not waitlisted
        return [reseated_by_user[signup.discord_user_id] for signup in signups]
    ordered = sorted(
        signups,
        key=lambda signup: (
            signup.fill,
            signup.signed_up_at,
            signup.discord_user_id,
        ),
    )
    admitted: list[EventSignup] = []
    admitted_prefs: list[tuple[EventRole, ...]] = []
    result_by_user: dict[int, EventSignup] = {}
    for signup in ordered:
        if signup.role is None:
            role, flex_roles = EventRole.DPS, ()
        else:
            role, flex_roles = normalize_stored_roles(
                capacity,
                signup.role,
                signup.flex_roles,
            )
        preferences = preferred_role_order(role, flex_roles)
        if EventRole.DPS not in preferences:
            preferences = (*preferences, EventRole.DPS)
            flex_roles = (*flex_roles, EventRole.DPS)
        if roster_admits(capacity, admitted_prefs, preferences):
            admitted.append(
                replace(signup, role=role, flex_roles=flex_roles)
            )
            admitted_prefs.append(preferences)
        else:
            result_by_user[signup.discord_user_id] = replace(
                signup,
                role=role,
                flex_roles=flex_roles,
                assigned_role=None,
                waitlisted=True,
            )
    solution = solve_roster(
        capacity,
        [
            RosterCandidate(signup.discord_user_id, preferences)
            for signup, preferences in zip(
                admitted, admitted_prefs, strict=True
            )
        ],
    )
    if solution is None:
        # Unreachable: every admission above kept the admitted set feasible.
        raise RuntimeError("rebalance admitted an infeasible roster")
    for signup in admitted:
        result_by_user[signup.discord_user_id] = replace(
            signup,
            assigned_role=solution[signup.discord_user_id],
            waitlisted=False,
        )
    return [result_by_user[signup.discord_user_id] for signup in signups]
