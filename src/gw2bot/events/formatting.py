from __future__ import annotations

import calendar
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import ceil
from zoneinfo import ZoneInfo

import discord

from gw2bot.config import Config
from gw2bot.events.models import (
    CATEGORY_EMOJI,
    EMOJI_ALACRITY,
    EMOJI_QUICKNESS,
    HEAL_ROLES,
    MAX_PARTICIPANTS_LIMIT,
    ROLE_EMOJI,
    SIGNUP_EDIT_REFILL_SECONDS,
    STATUS_COLORS,
    STATUS_EMOJI,
    CategoryCapacity,
    Event,
    EventCategory,
    EventRole,
    EventSignup,
    EventStatus,
    RepeatFrequency,
    RosterUpdate,
    count_roster,
    is_roster_full,
    mentee_holder,
    mentee_waitlist,
)
from gw2bot.core.message_chunks import DISCORD_MESSAGE_LIMIT, pack_message_lines

EVENT_DATETIME_FORMAT = "%m.%d.%Y %H:%M"
EVENT_DATETIME_PLACEHOLDER = "MM.dd.yyyy HH:mm"
EVENT_DATE_FORMAT = "%m.%d.%Y"
# A repeating event's end is written after its start, past this separator:
# `04.11.2026 20:00,04.13.2026`. The time may be left off the end, which then
# lasts the whole of that day.
SERIES_END_SEPARATOR = ","
# What the start box holds at most: a start, the separator, an end with its own
# time, and room for a space either side of the separator.
EVENT_SCHEDULE_MAX_LENGTH = 40
EVENT_SCHEDULE_HINT = (
    "Repeating? End it after a comma, as MM.dd.yyyy or MM.dd.yyyy HH:mm"
)
# An end given as a date alone lasts until the last minute of that day, so a
# run starting at any time on it still happens.
_END_OF_DAY = (23, 59)
EVENT_DURATION_PATTERN = re.compile(r"^(\d{1,3}):([0-5]\d)$")
MAX_PARTICIPANTS_PATTERN = re.compile(r"^(-1|\d{1,3})$")
# What a commander types to put a headcount event back on its category's size.
MAX_PARTICIPANTS_DEFAULT_TEXT = "-1"
EMBED_FIELD_VALUE_LIMIT = 1024
EMBED_TOTAL_LIMIT = 6000
EMBED_TITLE_LIMIT = 256
EMBED_FOOTER_LIMIT = 2048
EMPTY_FIELD_TEXT = "—"
# Stands in for a value the commander has not reached yet in the creation flow,
# so the step-one preview keeps the shape of the finished event.
DRAFT_PENDING_TEXT = "Not set yet"
# What an event whose commander left the requirements blank shows for them.
NO_REQUIREMENTS_TEXT = "None"
MENTEE_FIELD_NAME = "🎓 Mentee"
# What the mentee slot shows while nobody with a seat holds it, which is also
# the post advertising that the leader is still looking for one.
MENTEE_OPEN_TEXT = "Open"
# How many members waiting for the mentee slot the post names. The field sits
# under the leader, ahead of the roster, and an over-long embed is trimmed from
# its last fields first - so an unbounded list here could push the roster
# itself out of an uncapped event's post. Everyone past this is counted.
MENTEE_WAITLIST_SHOWN = 5
# Marks a waitlisted member, both as the Waitlist section header and as the
# prefix on a waitlisted entry listed under its Healer/DPS section.
WAITLIST_EMOJI = "⌛️"
# Follows the mention of a member who signed up as a fill, wherever the post
# lists them, so nobody mistakes their seat for one that is settled.
FILL_MARKER = "(fill)"
# The largest role-less squad still listed in a single column of participants.
# A ten-seat roster stays short enough to read down one column; a larger one
# (World vs. World and Open World at fifty, or an uncapped General roster that
# has no ceiling at all) is split across two columns so the embed does not run
# on for screens.
SINGLE_COLUMN_SQUAD_SIZE = 10
_TRUNCATION_MARKER = "…"
# Where the calendar field sends a member who wants the whole schedule rather
# than the one event in front of them. The page lives below the site root, so
# the path is spelled out here rather than assumed from web_base_url.
CALENDAR_PATH = "/calendar"
CALENDAR_FIELD_NAME = "🗓️ Calendar"

_WEEKDAY_NAMES = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def parse_event_datetime(text: str, timezone: ZoneInfo) -> datetime:
    try:
        parsed = datetime.strptime(text.strip(), EVENT_DATETIME_FORMAT)
    except ValueError as exc:
        raise ValueError(
            f"The date and time must match `{EVENT_DATETIME_PLACEHOLDER}`, "
            "for example `12.31.2026 20:00`."
        ) from exc
    return parsed.replace(tzinfo=timezone).astimezone(UTC)


def format_event_datetime(value: datetime, timezone: ZoneInfo) -> str:
    return value.astimezone(timezone).strftime(EVENT_DATETIME_FORMAT)


def parse_series_end(text: str, timezone: ZoneInfo) -> datetime:
    """Read a repeating event's end, with or without a time of day.

    A date alone means the whole of that day: it is read as 23:59 there, so a
    run starting at any time on the end date still takes place.
    """
    cleaned = text.strip()
    try:
        parsed = datetime.strptime(cleaned, EVENT_DATETIME_FORMAT)
    except ValueError:
        try:
            parsed = datetime.strptime(cleaned, EVENT_DATE_FORMAT).replace(
                hour=_END_OF_DAY[0],
                minute=_END_OF_DAY[1],
            )
        except ValueError as exc:
            raise ValueError(
                "The end after the comma must match `MM.dd.yyyy` or "
                f"`{EVENT_DATETIME_PLACEHOLDER}`, for example `12.31.2026` "
                "or `12.31.2026 20:00`."
            ) from exc
    return parsed.replace(tzinfo=timezone).astimezone(UTC)


def parse_event_schedule(
    text: str,
    timezone: ZoneInfo,
    *,
    repeats: bool,
) -> tuple[datetime, datetime | None]:
    """Read the start box: a start, then optionally the series' end.

    Returns the start and the end, both in UTC; the end is None when none was
    given. An end is refused on an event that does not repeat, because there
    it could only be mistaken for when the run finishes - which is the
    duration's job - and silently dropping it would hide that. It is also
    refused when it falls before the start, which would leave no run at all.
    Whether the start is in the future is the caller's to check.
    """
    start_text, separator, end_text = text.partition(SERIES_END_SEPARATOR)
    start = parse_event_datetime(start_text, timezone)
    if not separator or not end_text.strip():
        # A trailing comma with nothing after it ends nothing, so it is read
        # as no end rather than refused over a stray keystroke.
        return start, None
    if not repeats:
        raise ValueError(
            "Only a repeating event can have an end date. Remove the part "
            "after the comma, or set the event to repeat. How long each run "
            "lasts is the duration."
        )
    end = parse_series_end(end_text, timezone)
    if end < start:
        raise ValueError(
            "The end must be on or after the event's start, "
            f"{format_event_datetime(start, timezone)}."
        )
    return start, end


def format_series_end(value: datetime, timezone: ZoneInfo) -> str:
    # An end read from a date alone is written back the same way, so the
    # start box shows what the commander typed rather than a 23:59 they never
    # chose.
    local = value.astimezone(timezone)
    if (local.hour, local.minute) == _END_OF_DAY:
        return local.strftime(EVENT_DATE_FORMAT)
    return local.strftime(EVENT_DATETIME_FORMAT)


def format_event_schedule(
    start: datetime,
    repeat_until: datetime | None,
    timezone: ZoneInfo,
) -> str:
    """The start box's text for a start and, when there is one, its end."""
    text = format_event_datetime(start, timezone)
    if repeat_until is None:
        return text
    end = format_series_end(repeat_until, timezone)
    return f"{text}{SERIES_END_SEPARATOR}{end}"


def parse_event_duration(text: str) -> int:
    match = EVENT_DURATION_PATTERN.match(text.strip())
    if match is None:
        raise ValueError(
            "The duration must match `HH:mm`, for example `01:30`."
        )
    minutes = int(match.group(1)) * 60 + int(match.group(2))
    if minutes <= 0:
        raise ValueError("The duration must be longer than zero minutes.")
    return minutes


def parse_max_participants(text: str) -> int | None:
    """Read a participant cap, where zero means no cap at all.

    None means the category's own size, asked for with -1.
    """
    stripped = text.strip()
    if (
        MAX_PARTICIPANTS_PATTERN.match(stripped) is None
        or int(stripped) > MAX_PARTICIPANTS_LIMIT
    ):
        raise ValueError(
            "The max participants must be a whole number from 0 (no limit) "
            f"to {MAX_PARTICIPANTS_LIMIT}, or "
            f"{MAX_PARTICIPANTS_DEFAULT_TEXT} for the category's default."
        )
    if stripped == MAX_PARTICIPANTS_DEFAULT_TEXT:
        return None
    return int(stripped)


def format_duration(minutes: int) -> str:
    hours, mins = divmod(minutes, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    return " ".join(parts) if parts else "0m"


def format_duration_input(minutes: int) -> str:
    # Re-parseable H:MM form for pre-filling the duration TextInput default,
    # unlike format_duration's "1h 30m" display form.
    hours, mins = divmod(minutes, 60)
    return f"{hours}:{mins:02d}"


def signup_edit_limit_message(tokens: float) -> str:
    # Shared by the settings-gear pre-check and the authoritative check in
    # apply_signup_edit, so a member sees one consistent explanation of the
    # edit rate limit wherever they hit it.
    wait_minutes = ceil(
        (1.0 - tokens) * SIGNUP_EDIT_REFILL_SECONDS / 60
    )
    return (
        "You have used all your signup edits for now. You can edit your "
        f"signup again in about {format_duration(wait_minutes)}."
    )


def parse_repeat_days(frequency: RepeatFrequency, text: str) -> tuple[int, ...]:
    entries = [entry.strip() for entry in text.split(",") if entry.strip()]
    if frequency in (RepeatFrequency.NONE, RepeatFrequency.DAILY):
        # Specific days are meaningless for non-repeating or daily events;
        # silently ignore anything entered rather than rejecting the whole
        # submission over a harmless extra field.
        return ()
    if not entries:
        raise ValueError(
            "Enter the day(s) for a weekly or monthly repeating event, "
            "separated by commas."
        )
    if frequency is RepeatFrequency.WEEKLY:
        days: list[int] = []
        for entry in entries:
            key = entry.casefold()
            matches = [
                index
                for index, name in enumerate(_WEEKDAY_NAMES)
                if name == key or (len(key) >= 3 and name.startswith(key))
            ]
            if len(matches) != 1:
                raise ValueError(
                    f"`{entry}` is not a day of the week. Use names such "
                    "as `Sunday, Wednesday`."
                )
            days.extend(matches)
        return tuple(sorted(set(days)))
    month_days: list[int] = []
    for entry in entries:
        if not entry.isdigit() or not 1 <= int(entry) <= 31:
            raise ValueError(
                f"`{entry}` is not a day of the month. Use numbers "
                "between 1 and 31, such as `1, 15, 30`."
            )
        month_days.append(int(entry))
    return tuple(sorted(set(month_days)))


def format_repeat_days(
    frequency: RepeatFrequency,
    repeat_days: tuple[int, ...],
) -> str:
    if frequency is RepeatFrequency.WEEKLY:
        return ", ".join(
            _WEEKDAY_NAMES[day].capitalize() for day in repeat_days
        )
    return ", ".join(str(day) for day in repeat_days)


def _clamped_month_day(year: int, month: int, day: int) -> int:
    return min(day, calendar.monthrange(year, month)[1])


def next_occurrence_start(
    frequency: RepeatFrequency,
    repeat_days: tuple[int, ...],
    previous_start: datetime,
    timezone: ZoneInfo,
) -> datetime:
    previous_local = previous_start.astimezone(timezone)
    previous_date = previous_local.date()

    def _at_event_time(day: date) -> datetime:
        return datetime(
            day.year,
            day.month,
            day.day,
            previous_local.hour,
            previous_local.minute,
            tzinfo=timezone,
        ).astimezone(UTC)

    if frequency is RepeatFrequency.DAILY:
        return _at_event_time(previous_date + timedelta(days=1))
    if frequency is RepeatFrequency.WEEKLY:
        if not repeat_days:
            raise ValueError("A weekly event needs at least one weekday")
        for offset in range(1, 8):
            candidate = previous_date + timedelta(days=offset)
            if candidate.weekday() in repeat_days:
                return _at_event_time(candidate)
        raise AssertionError("unreachable: a weekday repeats within 7 days")
    if frequency is RepeatFrequency.MONTHLY:
        if not repeat_days:
            raise ValueError("A monthly event needs at least one month day")
        year, month = previous_date.year, previous_date.month
        for _ in range(24):
            candidates = sorted(
                {
                    _clamped_month_day(year, month, day)
                    for day in repeat_days
                }
            )
            for day in candidates:
                candidate = date(year, month, day)
                if candidate > previous_date:
                    return _at_event_time(candidate)
            year, month = (year, month + 1) if month < 12 else (year + 1, 1)
        raise AssertionError("unreachable: a month day repeats within a year")
    raise ValueError("A non-repeating event has no next occurrence")


def compute_status(
    start_time: datetime,
    duration_minutes: int,
    now: datetime,
    roster_full: bool,
) -> EventStatus:
    end_time = start_time + timedelta(minutes=duration_minutes)
    if now >= end_time:
        return EventStatus.OVER
    if now >= start_time:
        return EventStatus.ONGOING
    if roster_full:
        return EventStatus.FULL
    return EventStatus.OPEN


def event_thread_name(
    status: EventStatus,
    start_time: datetime,
    timezone: ZoneInfo,
) -> str:
    start_local = start_time.astimezone(timezone)
    return (
        f"{STATUS_EMOJI[status]} | {start_local:%m.%d.%Y} | "
        f"{start_local:%H:%M}"
    )


def format_role_groups(roles: tuple[EventRole, ...]) -> str:
    heal_emoji = [ROLE_EMOJI[role] for role in roles if role in HEAL_ROLES]
    dps_emoji = [ROLE_EMOJI[role] for role in roles if role not in HEAL_ROLES]
    parts: list[str] = []
    if heal_emoji:
        parts.append(f"Heal ({','.join(heal_emoji)})")
    if dps_emoji:
        parts.append(f"DPS ({','.join(dps_emoji)})")
    return " | ".join(parts)


ROSTER_UPDATE_HEADER = "🔀 **Roster update**"

PING_ANNOUNCEMENT_HEADER = "📣 **Event posted**"
PING_REQUIREMENTS_HEADER = "📌 **Requirements:**"


def roster_update_messages(update: RosterUpdate) -> list[str]:
    """Announce a roster mutation, split to stay inside Discord's limit.

    One batched thread message per roster mutation: every reassigned member,
    waitlist promotion and move up into the mentee slot is listed once, so a
    single signup or departure never produces more than one ping. That is
    almost always a single message - a mutation moves a handful of members -
    but an uncapped category (General) has no bound on its roster, and
    switching a capped event to one promotes the whole waitlist at once, which
    can outgrow a single message. The lines are therefore split over as many
    messages as they need, each repeating the header so every part reads as a
    roster update on its own.
    Returns an empty list when there is nothing to announce.
    """
    if not update.has_changes:
        return []
    lines: list[str] = []
    for change in update.reassigned:
        lines.append(
            f"└ <@{change.discord_user_id}>: "
            f"{ROLE_EMOJI[change.old_role]} {change.old_role.value} → "
            f"{ROLE_EMOJI[change.new_role]} {change.new_role.value}"
        )
    for signup in update.promoted:
        if signup.assigned_role is not None:
            seat = (
                f" as {ROLE_EMOJI[signup.assigned_role]} "
                f"{signup.assigned_role.value}"
            )
        else:
            seat = ""
        lines.append(
            f"└ <@{signup.discord_user_id}> moved up from the waitlist{seat}"
        )
    for signup in update.demoted:
        lines.append(
            f"└ <@{signup.discord_user_id}> {FILL_MARKER} moved to the "
            "waitlist to make room"
        )
    for signup in update.mentee_promoted:
        lines.append(
            f"└ <@{signup.discord_user_id}> moved up from the mentee waitlist "
            "and is now the 🎓 mentee"
        )
    return _chunk_message_lines(ROSTER_UPDATE_HEADER, lines)


def _chunk_message_lines(header: str, lines: list[str]) -> list[str]:
    return pack_message_lines(lines, prefix=header, limit=DISCORD_MESSAGE_LIMIT)


@dataclass(frozen=True, slots=True)
class ReminderMessage:
    content: str
    # Exactly the members this message means to ping. A title is author-written
    # text that lands in the same message, so it can carry mention syntax of its
    # own; the sender turns this into the message's allowed mentions, and
    # anything the title tries to reach stays inert text.
    discord_user_ids: tuple[int, ...]


def reminder_messages(
    title: str,
    start_time: datetime,
    discord_user_ids: Sequence[int],
) -> list[ReminderMessage]:
    """Ping the given members about an event that is about to start.

    The start is rendered as a Discord relative timestamp, so every member
    reads it in their own locale and it stays correct whichever reminder they
    are looking at ("in an hour", "in 15 minutes", "now").

    A roster can hold fifty members, whose mentions plus a long title can
    outgrow a single Discord message, so the mentions are split over as many
    messages as they need and each one repeats the event line and carries the
    members it pings. Returns an empty list when there is nobody to ping, so a
    caller never sends a bare colon.
    """
    if not discord_user_ids:
        return []
    # Keep at least half the message for mentions: a title is capped well below
    # that by the creation modal, but a stored one from elsewhere must not be
    # able to squeeze the ping it belongs to out of the message.
    suffix = f": {title} starts <t:{int(start_time.timestamp())}:R>"
    if len(suffix) > DISCORD_MESSAGE_LIMIT // 2:
        keep = (
            DISCORD_MESSAGE_LIMIT // 2
            - (len(suffix) - len(title))
            - len(_TRUNCATION_MARKER)
        )
        suffix = suffix.replace(
            title,
            title[:keep].rstrip() + _TRUNCATION_MARKER,
            1,
        )
    messages: list[ReminderMessage] = []
    current = ""
    mentioned: list[int] = []
    for discord_user_id in discord_user_ids:
        mention = f"<@{discord_user_id}>"
        candidate = f"{current} {mention}" if current else mention
        if current and len(candidate) + len(suffix) > DISCORD_MESSAGE_LIMIT:
            messages.append(
                ReminderMessage(f"{current}{suffix}", tuple(mentioned))
            )
            current = mention
            mentioned = [discord_user_id]
        else:
            current = candidate
            mentioned.append(discord_user_id)
    messages.append(ReminderMessage(f"{current}{suffix}", tuple(mentioned)))
    return messages


def _chunk_lines(lines: list[str]) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > EMBED_FIELD_VALUE_LIMIT and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [EMPTY_FIELD_TEXT]


def _add_chunked_field(
    embed: discord.Embed,
    name: str,
    lines: list[str],
) -> None:
    for index, value in enumerate(_chunk_lines(lines)):
        embed.add_field(
            name=name if index == 0 else "​",
            value=value,
            inline=False,
        )


def _split_columns(lines: list[str]) -> tuple[list[str], list[str]]:
    # The left column takes the extra line on an odd count, so a reader follows
    # the roster down the left column and then down the right one.
    half = ceil(len(lines) / 2)
    return lines[:half], lines[half:]


def _add_two_column_field(
    embed: discord.Embed,
    name: str,
    lines: list[str],
) -> None:
    left_lines, right_lines = _split_columns(lines)
    left = _chunk_lines(left_lines)
    right = _chunk_lines(right_lines) if right_lines else []
    for index in range(max(len(left), len(right))):
        if index:
            # Discord packs up to three inline fields into one row, so without
            # a full-width spacer a continuation pair would be pulled up beside
            # the previous row's left column and break the two columns.
            embed.add_field(name="​", value="​", inline=False)
        embed.add_field(
            name=name if index == 0 else "​",
            value=left[index] if index < len(left) else "​",
            inline=True,
        )
        embed.add_field(
            name="​",
            value=right[index] if index < len(right) else "​",
            inline=True,
        )


def _mention(signup: EventSignup) -> str:
    mention = f"<@{signup.discord_user_id}>"
    return f"{mention} {FILL_MARKER}" if signup.fill else mention


def _member_line(signup: EventSignup) -> str:
    role = signup.assigned_role or signup.role
    emoji = f"{ROLE_EMOJI[role]} " if role is not None else ""
    return f"└ {emoji}{_mention(signup)}"


def _waitlisted_member_line(signup: EventSignup) -> str:
    # A waitlisted member has no assigned_role, so the boon type shown comes from
    # the role they requested. The hourglass marks them as waitlisted and sits
    # before that boon emoji, so a reader can tell them apart from the seated
    # members listed above without consulting the separate Waitlist section.
    role = signup.assigned_role or signup.role
    emoji = f"{ROLE_EMOJI[role]} " if role is not None else ""
    return f"└ {WAITLIST_EMOJI} {emoji}{_mention(signup)}"


def _mentee_lines(signups: list[EventSignup]) -> list[str]:
    # The holder first, then whoever is waiting for the slot in the order they
    # asked, marked the way the roster marks its own waitlist.
    holder = mentee_holder(signups)
    lines = [
        f"<@{holder.discord_user_id}>"
        if holder is not None
        else MENTEE_OPEN_TEXT
    ]
    waiting = mentee_waitlist(signups)
    lines.extend(
        f"└ {WAITLIST_EMOJI} <@{signup.discord_user_id}>"
        for signup in waiting[:MENTEE_WAITLIST_SHOWN]
    )
    if len(waiting) > MENTEE_WAITLIST_SHOWN:
        lines.append(
            f"└ {WAITLIST_EMOJI} …and {len(waiting) - MENTEE_WAITLIST_SHOWN} "
            "more"
        )
    return lines


def _role_group_lines(signups: list[EventSignup]) -> list[str]:
    lines: list[str] = []
    for signup in signups:
        roles = tuple(role for role in (signup.role,) if role is not None)
        roles += signup.flex_roles
        described = format_role_groups(roles)
        lines.append(_mention(signup))
        lines.append(f"└ {described}" if described else "└ Participant")
    return lines


def _embed_title(category: EventCategory | None, title: str) -> str:
    # The category emoji is prefixed to the title, but a custom-emoji string
    # such as "<:fractal:...>" counts in full toward Discord's 256-character
    # title limit. A user-entered title may already be at that limit, so
    # reserve room for the prefix and truncate the title rather than letting
    # the API reject the whole embed as an invalid form body. A draft preview
    # may not have a category yet, in which case there is no prefix.
    prefix = f"{CATEGORY_EMOJI[category]} " if category is not None else ""
    budget = EMBED_TITLE_LIMIT - len(prefix)
    if len(title) > budget:
        keep = budget - len(_TRUNCATION_MARKER)
        title = title[:keep].rstrip() + _TRUNCATION_MARKER
    return f"{prefix}{title}"


def _uses_two_participant_columns(capacity: CategoryCapacity) -> bool:
    # An uncapped roster has no ceiling to keep it short, so it always gets the
    # two-column layout; a capped one gets it once the squad outgrows what one
    # column holds comfortably.
    if capacity.total is None:
        return True
    return capacity.total > SINGLE_COLUMN_SQUAD_SIZE


def _healer_section_name(capacity: CategoryCapacity) -> str:
    label = "Support" if capacity.heals_are_supports else "Healer"
    return f"💚 {label}"


def _participants_name(count: int, capacity: CategoryCapacity) -> str:
    # An uncapped category (General) has no denominator to show, so the header
    # is a plain headcount rather than "n/None".
    if capacity.total is None:
        return f"👥 Participants ({count})"
    return f"👥 Participants ({count}/{capacity.total})"


def calendar_link(config: Config) -> str | None:
    """The calendar URL an event embed links to, or None.

    Only a calendar that is actually being served is advertised: pointing
    members at a page this deployment does not answer would be worse than
    saying nothing. web_base_url is validated to carry its scheme, which the
    link needs for Discord to make it clickable.
    """
    if not config.web_calendar_enabled or config.web_base_url is None:
        return None
    base = config.web_base_url.strip().rstrip("/")
    if not base:
        return None
    return f"{base}{CALENDAR_PATH}"


def _calendar_field_value(calendar_url: str) -> str | None:
    # The link reads as the bare "host/calendar"; the scheme lives only in
    # the target, where Discord needs it.
    shown = calendar_url
    for scheme in ("https://", "http://"):
        if shown.lower().startswith(scheme):
            shown = shown[len(scheme) :]
            break
    value = f"[{shown}]({calendar_url})"
    # Nothing bounds the length of /settings web_base_url, and Discord refuses
    # a field over its own limit outright - which would fail every post and
    # every refresh of the event. Dropping the link keeps the event postable.
    if len(value) > EMBED_FIELD_VALUE_LIMIT:
        return None
    return value


def _finish_event_embed(
    embed: discord.Embed,
    event_id_text: str,
    calendar_url: str | None,
) -> None:
    """Add the footer and the calendar field, and fit the embed to Discord.

    The calendar field is the last field on the embed, so it is added after
    the roster is trimmed: _fit_within_total_limit reclaims budget from the
    trailing fields first, and the link would otherwise be the first thing it
    dropped. Its length is reserved up front instead.
    """
    embed.set_footer(text=event_footer_text(event_id_text))
    value = (
        _calendar_field_value(calendar_url)
        if calendar_url is not None
        else None
    )
    if value is None:
        _fit_within_total_limit(embed)
        return
    _fit_within_total_limit(
        embed,
        reserve=len(CALENDAR_FIELD_NAME) + len(value),
    )
    embed.add_field(name=CALENDAR_FIELD_NAME, value=value, inline=False)


def event_footer_text(event_id_text: str) -> str:
    """The footer every event embed carries: which event it is.

    The commands that ask for an eventID read it off this line.
    """
    return f"eventID: {event_id_text}"[:EMBED_FOOTER_LIMIT]


def _add_role_roster_fields(
    embed: discord.Embed,
    capacity: CategoryCapacity,
    signups: list[EventSignup],
    active: list[EventSignup],
    waitlisted: list[EventSignup],
) -> None:
    counts = count_roster(signups)
    embed.add_field(
        name=_participants_name(counts.active, capacity),
        value="​",
        inline=False,
    )
    healers = [
        signup
        for signup in active
        if signup.assigned_role in HEAL_ROLES
    ]
    dps = [
        signup
        for signup in active
        if signup.assigned_role is not None
        and signup.assigned_role not in HEAL_ROLES
    ]
    # Waitlisted members carry no assigned_role, so they are grouped by the
    # role they requested and listed under the same section, below the
    # seated members. They are not folded into the "x/capacity" count, which
    # only reflects seated members.
    waitlisted_healers = [
        signup for signup in waitlisted if signup.role in HEAL_ROLES
    ]
    waitlisted_dps = [
        signup for signup in waitlisted if signup.role not in HEAL_ROLES
    ]
    # Dungeon rosters are role-based for boon and DPS composition but
    # deliberately have no healer seats. Do not advertise an unusable
    # "Healer (0/0)" section for that zero-capacity role.
    if capacity.healers:
        _add_chunked_field(
            embed,
            f"{_healer_section_name(capacity)} "
            f"({len(healers)}/{capacity.healers})",
            [_member_line(signup) for signup in healers]
            + [
                _waitlisted_member_line(signup)
                for signup in waitlisted_healers
            ],
        )
    _add_chunked_field(
        embed,
        f"⚔️ DPS ({len(dps)}/{capacity.dps})",
        [_member_line(signup) for signup in dps]
        + [_waitlisted_member_line(signup) for signup in waitlisted_dps],
    )
    # PvP has no boons to cover, so a "0/0" tally would only be noise.
    if capacity.has_boons:
        embed.add_field(
            name="Boons",
            value=(
                f"{EMOJI_ALACRITY} {counts.alacrity}/{capacity.alacrity}"
                f" | {EMOJI_QUICKNESS} "
                f"{counts.quickness}/{capacity.quickness}"
            ),
            inline=False,
        )
    # Flexroles and Waitlist are only shown when populated, so an empty
    # section never clutters the embed.
    flexers = [signup for signup in active if signup.flex_roles]
    if flexers:
        _add_chunked_field(
            embed,
            "🔁 Flexroles",
            _role_group_lines(flexers),
        )
    if waitlisted:
        _add_chunked_field(
            embed,
            f"{WAITLIST_EMOJI} Waitlist",
            _role_group_lines(waitlisted),
        )


def _add_headcount_roster_fields(
    embed: discord.Embed,
    capacity: CategoryCapacity,
    active: list[EventSignup],
    waitlisted: list[EventSignup],
) -> None:
    participant_lines = [_member_line(signup) for signup in active]
    participants_name = _participants_name(len(active), capacity)
    if _uses_two_participant_columns(capacity):
        _add_two_column_field(embed, participants_name, participant_lines)
    else:
        _add_chunked_field(embed, participants_name, participant_lines)
    if waitlisted:
        _add_chunked_field(
            embed,
            f"{WAITLIST_EMOJI} Waitlist",
            [_member_line(signup) for signup in waitlisted],
        )


def event_embed(
    event: Event,
    signups: list[EventSignup],
    status: EventStatus,
    event_id_text: str | None = None,
    start_time: datetime | None = None,
    calendar_url: str | None = None,
) -> discord.Embed:
    capacity = event.capacity
    active = [signup for signup in signups if not signup.waitlisted]
    waitlisted = [signup for signup in signups if signup.waitlisted]
    embed = discord.Embed(
        title=_embed_title(event.category, event.title),
        description=event.description,
        color=STATUS_COLORS[status],
    )
    start = start_time if start_time is not None else event.start_time
    start_epoch = int(start.timestamp())
    # Date & Time, Duration, and Leader share one row via inline fields.
    embed.add_field(
        name="📅 Date & Time",
        value=f"<t:{start_epoch}:f>",
        inline=True,
    )
    embed.add_field(
        name="⏳ Duration",
        value=format_duration(event.duration_minutes),
        inline=True,
    )
    embed.add_field(
        name="👑 Leader",
        value=f"<@{event.leader_discord_id}>",
        inline=True,
    )
    if event.mentee_enabled:
        # Straight under the leader, whom the mentee co-leads with. Only an
        # event offering the slot shows it: most never will.
        _add_chunked_field(embed, MENTEE_FIELD_NAME, _mentee_lines(signups))
    # Always shown, so a member never has to wonder whether an event without
    # requirements simply predates them.
    embed.add_field(
        name="📌 Requirements",
        value=requirements_text(event.requirements),
        inline=False,
    )

    if capacity.has_roles:
        _add_role_roster_fields(embed, capacity, signups, active, waitlisted)
    else:
        _add_headcount_roster_fields(embed, capacity, active, waitlisted)

    footer_id = event_id_text if event_id_text is not None else str(
        event.event_id
    )
    _finish_event_embed(embed, footer_id, calendar_url)
    return embed


def _fit_within_total_limit(embed: discord.Embed, reserve: int = 0) -> None:
    # Discord rejects any embed whose title, description, field names/values
    # and footer exceed 6000 characters in aggregate. A long author
    # description combined with a growing roster (the waitlist is unbounded)
    # can cross that line, which would make every signup/removal edit fail and
    # leave the public message stale forever. Reclaim budget from the author
    # description first, then from trailing roster fields, so the embed always
    # stays sendable. `reserve` holds back room for a field added afterwards.
    limit = EMBED_TOTAL_LIMIT - reserve
    if len(embed) <= limit:
        return
    if embed.description:
        overflow = len(embed) - limit
        keep = len(embed.description) - overflow - len(_TRUNCATION_MARKER)
        if keep > 0:
            embed.description = (
                embed.description[:keep].rstrip() + _TRUNCATION_MARKER
            )
        else:
            embed.description = None
    while len(embed) > limit and embed.fields:
        index = len(embed.fields) - 1
        field = embed.fields[index]
        value = field.value or ""
        overflow = len(embed) - limit
        if len(value) > overflow + len(_TRUNCATION_MARKER):
            trimmed = value[: len(value) - overflow - len(_TRUNCATION_MARKER)]
            embed.set_field_at(
                index,
                name=field.name,
                value=trimmed.rstrip() + _TRUNCATION_MARKER,
                inline=field.inline,
            )
        else:
            embed.remove_field(index)


def details_preview_embed(
    category: EventCategory | None,
    title: str,
    description: str,
    channel_id: int | None,
    leader_discord_id: int,
    event_id_text: str = EMPTY_FIELD_TEXT,
    calendar_url: str | None = None,
) -> discord.Embed:
    """Render the event as far as the details step has defined it.

    Mirrors event_embed's layout so the commander recognises the same event
    once the schedule fills the pending fields in. The roster sections are
    absent rather than empty: a draft has no signups, and capacity follows from
    the category alone, which the final preview already shows.
    """
    embed = discord.Embed(
        title=_embed_title(category, title),
        description=description or EMPTY_FIELD_TEXT,
        color=STATUS_COLORS[EventStatus.OPEN],
    )
    embed.add_field(
        name="📅 Date & Time",
        value=DRAFT_PENDING_TEXT,
        inline=True,
    )
    embed.add_field(name="⏳ Duration", value=DRAFT_PENDING_TEXT, inline=True)
    embed.add_field(
        name="👑 Leader",
        value=f"<@{leader_discord_id}>",
        inline=True,
    )
    embed.add_field(
        name="📢 Posted in",
        value=(
            f"<#{channel_id}>"
            if channel_id is not None
            else DRAFT_PENDING_TEXT
        ),
        inline=False,
    )
    _finish_event_embed(embed, event_id_text, calendar_url)
    return embed


def details_confirm_embed() -> discord.Embed:
    return discord.Embed(
        title="Create new event",
        description=(
            "Above is the event so far. Press **Next** to enter the "
            "schedule, or change something first."
            "\n\n*Date & time, duration and repeat settings come next "
            "(step 2 of 3).*"
        ),
    )


def confirm_embed() -> discord.Embed:
    return discord.Embed(
        title="Create new event",
        description=(
            "Above is what the event will look like. Would you like to "
            "post the event or change something?"
        ),
    )


def edit_confirm_embed() -> discord.Embed:
    return discord.Embed(
        title="Edit event",
        description=(
            "Above is what the event will look like after your changes. "
            "Would you like to save them or change something else?"
        ),
    )


def roster_edit_embed() -> discord.Embed:
    return discord.Embed(
        title="Edit roster",
        description=(
            "This event is already in progress, so its details are fixed and "
            "only its roster can still be changed. Above is the roster as it "
            "stands now."
        ),
    )


def format_role_mentions(role_ids: Sequence[int]) -> str:
    """The mentions carrying an event post's role pings.

    Sent as the message content rather than as part of the embed, which is what
    puts them above the embed - and what makes them actually ping, since
    Discord never notifies for a mention inside an embed.
    """
    return " ".join(f"<@&{role_id}>" for role_id in role_ids)


def message_link(guild_id: int, channel_id: int, message_id: int) -> str:
    """The jump link Discord resolves to one message."""
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"


def requirements_text(requirements: str) -> str:
    """What an event's requirements read as, wherever they are shown."""
    return requirements or NO_REQUIREMENTS_TEXT


def ping_announcement_content(
    title: str,
    start_time: datetime,
    role_ids: Sequence[int],
    link: str,
    requirements: str = "",
) -> str:
    """Announce an event that was posted somewhere its roles will not see it.

    A forum post only notifies the members already following it, so an event
    sent into one pings its roles from a channel of its own instead, and the
    announcement has to carry them back: the link is left bare rather than
    wrapped in angle brackets so Discord renders its preview of the post.

    The start is a relative timestamp for the same reason the reminders use
    one - every member reads it in their own locale. The requirements come
    along so a pinged member can tell whether the run is for them before
    opening it; an event without any says "None" rather than leaving the
    member to guess.

    Nothing here can outgrow a Discord message: an event carries at most three
    roles, and its title and requirements are capped at the lengths the
    creation modals accept.
    """
    lines = [
        f"{PING_ANNOUNCEMENT_HEADER} {title} starts "
        f"<t:{int(start_time.timestamp())}:R>",
        f"{PING_REQUIREMENTS_HEADER} {requirements_text(requirements)}",
    ]
    # Last, so Discord's preview of the post renders below everything else.
    lines.append(link)
    if role_ids:
        # An announcement is only ever sent because there are roles to ping, so
        # this is empty only when a later edit dropped every one of them. The
        # line is left out rather than sent blank, because the announcement
        # still has to carry the title and the time it was edited to correct.
        lines.insert(0, format_role_mentions(role_ids))
    return "\n".join(lines)


def describe_ping_roles(role_ids: Sequence[int]) -> str:
    # Shown in the preview's confirmation embed, where the mentions render as
    # role chips without notifying anybody.
    if not role_ids:
        return "No roles are pinged when it is posted"
    return f"Pings {format_role_mentions(role_ids)} when it is posted"


def describe_repeat(
    frequency: RepeatFrequency,
    repeat_days: tuple[int, ...],
    until_text: str | None = None,
) -> str:
    # until_text is the series' end as format_series_end writes it, so the
    # preview names the last day in the same form the commander typed it.
    if frequency is RepeatFrequency.NONE:
        return "Does not repeat"
    if frequency is RepeatFrequency.DAILY:
        text = "Repeats daily"
    else:
        days = format_repeat_days(frequency, repeat_days)
        if frequency is RepeatFrequency.WEEKLY:
            text = f"Repeats weekly on {days}"
        else:
            text = f"Repeats monthly on day(s) {days}"
    if until_text is not None:
        text += f" until {until_text}"
    return text


def category_choices() -> list[EventCategory]:
    return list(EventCategory)

