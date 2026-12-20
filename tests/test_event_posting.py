import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import combinations_with_replacement
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import discord
import pytest
from sqlalchemy.exc import SQLAlchemyError

from gw2bot.core.discord_utils import GuildMembership
from gw2bot.events import posting
from gw2bot.events.posting import messages as posting_messages
from gw2bot.events.posting import roster as posting_roster
from gw2bot.events.models import (
    CATEGORY_CAPACITIES,
    AutoSignupChoice,
    CategoryCapacity,
    EventCategory,
    EventRole,
    EventSignup,
    EventStatus,
    MenteeStatus,
    RepeatFrequency,
    RoleChange,
    RosterCandidate,
    RosterUpdate,
    count_roster,
    fitting_roles,
    is_roster_full,
    normalize_stored_roles,
    preferred_role_order,
    roster_admits,
    roster_shortfall,
    rebalance_signups,
    seated_candidates,
    settle_roster,
    solve_roster,
    supported_roles,
)
from gw2bot.events.posting import (
    RosterUnreadable,
    apply_auto_signups,
    apply_fill_choice,
    change_signup_fill,
    apply_signup_edit,
    cancel_occurrence,
    check_roster_membership,
    post_pending_occurrence,
    complete_signup,
    delete_event_posts,
    departed_roster_members,
    disable_auto_signup,
    ensure_next_recurring_occurrence,
    is_last_run_of_series,
    merge_roster_updates,
    notify_roster_update,
    occurrence_status,
    post_occurrence,
    prune_departed_signups,
    prune_superseded_occurrences,
    rebalance_occurrence_roster,
    refresh_occurrence_message,
    refresh_retired_posts,
    remove_signup,
    repost_occurrence,
    seat_signup,
    set_mentee_request,
    split_event_history,
    sweep_stale_announcement,
)
from gw2bot.events.formatting import roster_update_messages
from gw2bot.events.store import EventStore
from gw2bot.core.logging_setup import SecretRegistry, configure_logging

from factories import (
    FakeGuild,
    default_config,
    forbidden_error,
    not_found_error,
    unknown_guild_error,
    web_enabled_config,
)

START = datetime(2027, 1, 30, 20, 0, tzinfo=UTC)
BEFORE_START = START - timedelta(hours=2)
# The roles the posting tests have events ping, all listed in /settings roles
# event_ping the way the picker would have required. A test about a role taken
# off the list narrows the config itself.
PINGABLE_ROLE_IDS = (11, 22, 33)


class FakeThread:
    def __init__(self, thread_id: int = 777):
        self.id = thread_id
        self.add_user = AsyncMock()
        self.remove_user = AsyncMock()
        self.edit = AsyncMock()
        self.delete = AsyncMock()
        self.send = AsyncMock()


class FakePingGuild:
    """Answers the role lookups the ping check makes before a post goes out.

    Permissive by default: every id resolves to a role, which is what the
    ordinary posting tests want. Pass explicit roles to exercise one that is
    gone.
    """

    def __init__(self, roles: dict[int, str] | None = None):
        self._roles = roles
        # Carried because a ping announcement links back to the post, and a
        # jump link is addressed by (server, channel, message).
        self.id = 5678

    def get_role(self, role_id: int) -> Any:
        if self._roles is None:
            return SimpleNamespace(id=role_id, name=f"Role {role_id}")
        name = self._roles.get(role_id)
        if name is None:
            return None
        return SimpleNamespace(id=role_id, name=name)


class FakeChannel:
    def __init__(
        self,
        channel_id: int = 1234,
        thread: FakeThread | None = None,
        guild: Any = None,
    ):
        self.id = channel_id
        self.type = discord.ChannelType.text
        self.guild = guild if guild is not None else FakePingGuild()
        self.thread = thread if thread is not None else FakeThread()
        self.sent: list[dict[str, Any]] = []
        self.partial_message = SimpleNamespace(
            edit=AsyncMock(),
            delete=AsyncMock(),
        )
        self.create_thread_error: Exception | None = None
        # BaseException so a test can cut a send off the way a cancelled
        # task or a shutdown does, not only the way Discord refuses one.
        self.send_error: BaseException | None = None

    async def send(
        self,
        *,
        embed: Any = None,
        view: Any = None,
        content: Any = None,
        allowed_mentions: Any = None,
    ) -> Any:
        if self.send_error is not None:
            error = self.send_error
            self.send_error = None
            raise error
        message = SimpleNamespace(
            id=555,
            create_thread=AsyncMock(return_value=self.thread),
            delete=AsyncMock(),
        )
        if self.create_thread_error is not None:
            message.create_thread = AsyncMock(
                side_effect=self.create_thread_error
            )
        self.sent.append(
            {
                "embed": embed,
                "view": view,
                "content": content,
                "allowed_mentions": allowed_mentions,
                "message": message,
            }
        )
        return message

    def get_partial_message(self, message_id: int) -> Any:
        return self.partial_message


class FakeForumPost(FakeThread):
    """A forum post that already exists: the bot may only post messages in it."""

    def __init__(
        self,
        thread_id: int = 901,
        archived: bool = False,
        guild: Any = None,
    ):
        super().__init__(thread_id)
        self.type = discord.ChannelType.public_thread
        self.guild = guild if guild is not None else FakePingGuild()
        self.archived = archived
        self.sent: list[dict[str, Any]] = []
        # BaseException so a test can cut a send off the way a cancelled
        # task or a shutdown does, not only the way Discord refuses one.
        self.send_error: BaseException | None = None
        self.partial_message = SimpleNamespace(
            edit=AsyncMock(),
            delete=AsyncMock(),
        )
        self.edit = AsyncMock(side_effect=self._edit)
        self.send = AsyncMock(side_effect=self._send)

    async def _edit(self, **fields: Any) -> None:
        # Discord clears the archive flag as part of the edit.
        if "archived" in fields:
            self.archived = bool(fields["archived"])

    async def _send(self, content: Any = None, **fields: Any) -> Any:
        if self.send_error is not None:
            error = self.send_error
            self.send_error = None
            raise error
        # A message inside a thread cannot carry a thread of its own, so this
        # deliberately has no create_thread: calling it would raise.
        message = SimpleNamespace(id=606, delete=AsyncMock())
        self.sent.append({**fields, "content": content, "message": message})
        return message

    def get_partial_message(self, message_id: int) -> Any:
        return self.partial_message


def forum_post_bot(
    store: EventStore,
    post: FakeForumPost,
    channel: FakeChannel | None = None,
    ping_channel: FakeChannel | None = None,
) -> Any:
    # The text channel comes along so a move between a channel and a post can be
    # exercised; the post is resolvable on its own, as its own channel.
    bot = cast(
        Any,
        FakeBot(store, channel if channel is not None else FakeChannel()),
    )
    bot._channels[post.id] = post
    if ping_channel is not None:
        bot._channels[ping_channel.id] = ping_channel
        bot._config = default_config(
            event_ping_channel_id=ping_channel.id,
            event_ping_role_ids=PINGABLE_ROLE_IDS,
        )
    return bot


class FakeUser:
    def __init__(self, user_id: int, display_name: str):
        self.id = user_id
        self.display_name = display_name
        self.send = AsyncMock()


class FakeBot:
    def __init__(
        self,
        store: EventStore,
        channel: FakeChannel,
        guild: Any = None,
    ):
        self.event_store = store
        self.event_timezone = ZoneInfo("UTC")
        # Role gates read their id off the config now, so the double carries
        # one with the shipped defaults, and the roles events may ping.
        self._config = default_config(event_ping_role_ids=PINGABLE_ROLE_IDS)
        self._channels: dict[int, Any] = {
            channel.id: channel,
            channel.thread.id: channel.thread,
        }
        # The server the roster membership checks ask about. None stands for a
        # bot that cannot reach one - the checks then leave the roster alone -
        # which is what most posting tests want, so they say nothing about
        # membership at all.
        self.guild = guild
        # Users are created on demand and kept, so a test can read back the
        # direct messages the bot sent to any of them.
        self.users: dict[int, FakeUser] = {}
        self.fetch_user_errors: dict[int, Exception] = {}
        self.dm_errors: dict[int, Exception] = {}
        # What reached the notification channel, as (content, embeds), so a
        # test can read back the audit lines an event's changes sent.
        self.notifications: list[tuple[str, list[discord.Embed]]] = []

    async def send_notification(
        self,
        message: str,
        embeds: Sequence[discord.Embed] = (),
    ) -> bool:
        self.notifications.append((message, list(embeds)))
        return True

    def get_guild(self, guild_id: int) -> Any:
        # The guilds intent is on, so the guild itself is cached; without the
        # members intent its member cache is not, which is the fetch-per-member
        # behaviour FakeGuild answers with.
        if self.guild is not None and guild_id == self.guild.id:
            return self.guild
        return None

    async def fetch_user(self, user_id: int) -> Any:
        error = self.fetch_user_errors.get(user_id)
        if error is not None:
            raise error
        user = self.users.get(user_id)
        if user is None:
            user = FakeUser(user_id, f"User {user_id}")
            dm_error = self.dm_errors.get(user_id)
            if dm_error is not None:
                user.send = AsyncMock(side_effect=dm_error)
            self.users[user_id] = user
        return user

    def get_channel(self, channel_id: int) -> Any:
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> Any:
        # Discord raises NotFound for a channel that is gone, so an unknown id
        # must surface that rather than a KeyError.
        if channel_id not in self._channels:
            raise not_found_error()
        return self._channels[channel_id]


@pytest.fixture
def store(tmp_path: Path):
    store = EventStore(str(tmp_path / "gw2bot.db"))
    yield store
    store.close()


@pytest.fixture
def channel() -> FakeChannel:
    return FakeChannel()


@pytest.fixture
def bot(store: EventStore, channel: FakeChannel) -> Any:
    return cast(Any, FakeBot(store, channel))


def create_event(
    store: EventStore,
    category: EventCategory = EventCategory.FRACTAL,
    repeat_frequency: RepeatFrequency = RepeatFrequency.NONE,
    repeat_days: tuple[int, ...] = (),
    delete_previous_on_repeat: bool = False,
    channel_id: int = 1234,
    ping_role_ids: tuple[int, ...] = (),
    requirements: str = "",
    max_participants: int | None = None,
    repeat_until: datetime | None = None,
):
    return store.create_event(
        category=category,
        title="Kitty Cleanup",
        description="Bring food.",
        channel_id=channel_id,
        leader_discord_id=42,
        start_time=START,
        duration_minutes=90,
        repeat_frequency=repeat_frequency,
        repeat_days=repeat_days,
        delete_previous_on_repeat=delete_previous_on_repeat,
        ping_role_ids=ping_role_ids,
        requirements=requirements,
        max_participants=max_participants,
        repeat_until=repeat_until,
    )


async def post_new_event(
    bot: Any,
    store: EventStore,
    category: EventCategory = EventCategory.FRACTAL,
    repeat_frequency: RepeatFrequency = RepeatFrequency.NONE,
    repeat_days: tuple[int, ...] = (),
    max_participants: int | None = None,
):
    event = create_event(
        store,
        category,
        repeat_frequency,
        repeat_days,
        max_participants=max_participants,
    )
    occurrence = store.create_occurrence(event.event_id, event.start_time)
    posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
    return event, posted


FRACTAL_CAPACITY = CATEGORY_CAPACITIES[EventCategory.FRACTAL]
RAID_CAPACITY = CATEGORY_CAPACITIES[EventCategory.RAID]
PVP_CAPACITY = CATEGORY_CAPACITIES[EventCategory.PVP]


def make_candidate(
    user_id: int,
    role: EventRole,
    flex_roles: tuple[EventRole, ...] = (),
) -> RosterCandidate:
    return RosterCandidate(
        discord_user_id=user_id,
        preferences=preferred_role_order(role, flex_roles),
    )


def make_signup(
    user_id: int,
    role: EventRole | None,
    assigned_role: EventRole | None = None,
    flex_roles: tuple[EventRole, ...] = (),
    waitlisted: bool = False,
    signed_up_at: datetime = START,
) -> EventSignup:
    return EventSignup(
        occurrence_id=1,
        discord_user_id=user_id,
        role=role,
        assigned_role=assigned_role,
        flex_roles=flex_roles,
        signed_up_at=signed_up_at,
        waitlisted=waitlisted,
    )


class TestSolveRoster:
    def test_five_step_worked_example(self) -> None:
        # The reference scenario for the matchmaking behaviour: each new
        # signup may flex the earlier ones aside, and everyone lands a seat.
        flexer = make_candidate(
            11,
            EventRole.QUICKNESS_DPS,
            (
                EventRole.ALACRITY_HEAL,
                EventRole.QUICKNESS_HEAL,
                EventRole.DPS,
            ),
        )
        rigid_quickness = make_candidate(12, EventRole.QUICKNESS_DPS)
        alacrity_flex = make_candidate(
            13,
            EventRole.ALACRITY_DPS,
            (EventRole.DPS,),
        )
        rigid_heal = make_candidate(14, EventRole.ALACRITY_HEAL)
        rigid_dps = make_candidate(15, EventRole.DPS)

        assert solve_roster(FRACTAL_CAPACITY, [flexer]) == {
            11: EventRole.QUICKNESS_DPS,
        }
        assert solve_roster(FRACTAL_CAPACITY, [flexer, rigid_quickness]) == {
            11: EventRole.ALACRITY_HEAL,
            12: EventRole.QUICKNESS_DPS,
        }
        assert solve_roster(
            FRACTAL_CAPACITY,
            [flexer, rigid_quickness, alacrity_flex],
        ) == {
            # Seniority: the earlier flexer keeps the alacrity heal seat, so
            # the later alacrity DPS falls to their flex instead.
            11: EventRole.ALACRITY_HEAL,
            12: EventRole.QUICKNESS_DPS,
            13: EventRole.DPS,
        }
        assert solve_roster(
            FRACTAL_CAPACITY,
            [flexer, rigid_quickness, alacrity_flex, rigid_heal],
        ) == {
            11: EventRole.DPS,
            12: EventRole.QUICKNESS_DPS,
            13: EventRole.DPS,
            14: EventRole.ALACRITY_HEAL,
        }
        assert solve_roster(
            FRACTAL_CAPACITY,
            [
                flexer,
                rigid_quickness,
                alacrity_flex,
                rigid_heal,
                rigid_dps,
            ],
        ) == {
            11: EventRole.DPS,
            12: EventRole.QUICKNESS_DPS,
            13: EventRole.DPS,
            14: EventRole.ALACRITY_HEAL,
            15: EventRole.DPS,
        }

    def test_flex_input_order_is_ignored(self) -> None:
        # Discord's multi-select does not reliably preserve click order, so
        # every ordering of the same flex set must produce one preference
        # tuple.
        orderings = [
            (
                EventRole.DPS,
                EventRole.QUICKNESS_HEAL,
                EventRole.ALACRITY_HEAL,
            ),
            (
                EventRole.ALACRITY_HEAL,
                EventRole.DPS,
                EventRole.QUICKNESS_HEAL,
            ),
            (
                EventRole.QUICKNESS_HEAL,
                EventRole.ALACRITY_HEAL,
                EventRole.DPS,
            ),
        ]
        expected = (
            EventRole.QUICKNESS_DPS,
            EventRole.QUICKNESS_HEAL,
            EventRole.ALACRITY_HEAL,
            EventRole.DPS,
        )
        for flexes in orderings:
            assert (
                preferred_role_order(EventRole.QUICKNESS_DPS, flexes)
                == expected
            )

    def test_scarcity_places_flexers_in_specialised_seats_first(self) -> None:
        # With quickness saturated, the flexer's fallback is chosen by
        # scarcity tier: the boon-heal seat wins over the boon-DPS seat even
        # though Alacrity DPS is declared earlier in the enum.
        solution = solve_roster(
            RAID_CAPACITY,
            [
                make_candidate(1, EventRole.QUICKNESS_DPS),
                make_candidate(2, EventRole.QUICKNESS_DPS),
                make_candidate(
                    3,
                    EventRole.QUICKNESS_DPS,
                    (
                        EventRole.ALACRITY_DPS,
                        EventRole.ALACRITY_HEAL,
                        EventRole.DPS,
                    ),
                ),
            ],
        )
        assert solution is not None
        assert solution[3] is EventRole.ALACRITY_HEAL

    def test_primary_outranks_all_flexes(self) -> None:
        # A scarcer flex never beats the role the user actually asked for.
        solution = solve_roster(
            FRACTAL_CAPACITY,
            [
                make_candidate(
                    11,
                    EventRole.DPS,
                    (EventRole.ALACRITY_HEAL, EventRole.QUICKNESS_HEAL),
                ),
            ],
        )
        assert solution == {11: EventRole.DPS}

    def test_infeasible_set_returns_none(self) -> None:
        rigid_heals = [
            make_candidate(11, EventRole.QUICKNESS_HEAL),
            make_candidate(12, EventRole.QUICKNESS_HEAL),
        ]
        assert (
            roster_shortfall(
                FRACTAL_CAPACITY,
                [candidate.preferences for candidate in rigid_heals],
            )
            is None
        )
        assert solve_roster(FRACTAL_CAPACITY, rigid_heals) is None

    def test_equal_timestamps_break_ties_by_user_id(self) -> None:
        larger_id = make_signup(20, EventRole.DPS, EventRole.DPS)
        smaller_id = make_signup(10, EventRole.DPS, EventRole.DPS)

        candidates = seated_candidates([larger_id, smaller_id])

        assert [
            candidate.discord_user_id for candidate in candidates
        ] == [10, 20]

    def test_seated_signup_without_a_role_is_rigid_dps(self) -> None:
        # Corrupt or legacy data (a category change that was never
        # rebalanced) must still occupy capacity rather than vanish from the
        # counts.
        legacy = make_signup(
            5,
            None,
            None,
            flex_roles=(EventRole.QUICKNESS_HEAL,),
        )
        assert seated_candidates([legacy])[0].preferences == (EventRole.DPS,)


class TestPostOccurrence:
    async def test_links_the_calendar_when_it_is_served(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The post is where a member meets the event, so it is also where the
        # rest of the schedule is advertised.
        bot._config = web_enabled_config()

        event, _ = await post_new_event(bot, store)

        embed = channel.sent[0]["embed"]
        assert embed.footer.text == f"eventID: {event.event_id}"
        assert embed.fields[-1].value == (
            "[gw2bot.example.com/calendar]"
            "(https://gw2bot.example.com/calendar)"
        )

    async def test_posts_message_with_thread_and_stores_ids(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await post_new_event(bot, store)

        assert posted.message_id == 555
        assert posted.thread_id == 777
        assert posted.status is EventStatus.OPEN
        # The channel is stored with the message, so a later edit or delete can
        # address it even after the event's channel has moved on.
        assert posted.channel_id == 1234
        assert len(channel.sent) == 1
        embed = channel.sent[0]["embed"]
        assert embed.footer.text == f"eventID: {event.event_id}"
        view = channel.sent[0]["view"]
        custom_ids = {
            item.item.custom_id
            for item in view.children
            if isinstance(item, discord.ui.DynamicItem)
        }
        occurrence_id = posted.occurrence_id
        assert custom_ids == {
            f"gw2bot:event-signup:{occurrence_id}",
            f"gw2bot:event-signout:{occurrence_id}",
            f"gw2bot:event-settings:{occurrence_id}",
        }

    async def test_no_ping_roles_sends_the_post_without_any_content(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        await post_new_event(bot, store)

        # An event that pings nobody must send exactly what it always sent, so
        # no empty line appears above the embed.
        assert channel.sent[0]["content"] is None
        assert channel.sent[0]["allowed_mentions"] is None

    async def test_ping_roles_are_mentioned_above_the_embed(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store, ping_role_ids=(11, 22))
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        await post_occurrence(bot, event, occurrence, BEFORE_START)

        # The mentions are the message content, which Discord renders above the
        # embed and - unlike a mention inside the embed - actually notifies.
        assert channel.sent[0]["content"] == "<@&11> <@&22>"
        mentions = channel.sent[0]["allowed_mentions"]
        assert [role.id for role in mentions.roles] == [11, 22]
        # Nothing but those roles may be pinged by an event post.
        assert mentions.everyone is False
        assert mentions.users is False

    async def test_a_role_taken_off_the_list_is_no_longer_pinged(
        self,
        store: EventStore,
    ) -> None:
        # The stored ids are a snapshot of what the picker offered months
        # earlier. A role an officer has since taken off /settings roles
        # event_ping would otherwise still be notified by every occurrence.
        channel = FakeChannel(
            guild=FakePingGuild({11: "Raiders", 22: "Moderators"})
        )
        bot = cast(Any, FakeBot(store, channel))
        bot._config = replace(bot._config, event_ping_role_ids=(11,))
        event = create_event(store, ping_role_ids=(11, 22))
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        await post_occurrence(bot, event, occurrence, BEFORE_START)

        assert channel.sent[0]["content"] == "<@&11>"
        mentions = channel.sent[0]["allowed_mentions"]
        assert [role.id for role in mentions.roles] == [11]

    async def test_a_deleted_role_is_no_longer_pinged(
        self,
        store: EventStore,
    ) -> None:
        channel = FakeChannel(guild=FakePingGuild({11: "Raiders"}))
        bot = cast(Any, FakeBot(store, channel))
        event = create_event(store, ping_role_ids=(11, 22))
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        await post_occurrence(bot, event, occurrence, BEFORE_START)

        assert channel.sent[0]["content"] == "<@&11>"

    async def test_the_post_still_goes_out_when_no_role_qualifies(
        self,
        store: EventStore,
    ) -> None:
        # Losing the ping must not cost the event its post.
        channel = FakeChannel()
        bot = cast(Any, FakeBot(store, channel))
        bot._config = replace(bot._config, event_ping_role_ids=())
        event = create_event(store, ping_role_ids=(11,))
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)

        assert posted.message_id == 555
        assert channel.sent[0]["content"] is None
        # The ids stay on the event, so listing the role again resumes it.
        stored = store.get_event(event.event_id)
        assert stored is not None
        assert stored.ping_role_ids == (11,)

    async def test_listing_a_role_again_resumes_its_pings(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            ping_role_ids=(11,),
        )
        listed = bot._config
        bot._config = replace(listed, event_ping_role_ids=())
        first = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, first, BEFORE_START)
        bot._config = listed
        second = store.create_occurrence(
            event.event_id,
            event.start_time + timedelta(days=1),
        )

        await post_occurrence(bot, event, second, BEFORE_START)

        # Nobody had to edit the event: it kept the role all along.
        assert [sent["content"] for sent in channel.sent] == [None, "<@&11>"]

    async def test_an_unresolvable_guild_pings_nobody(
        self,
        store: EventStore,
    ) -> None:
        # Nothing can be checked, so nothing is notified.
        channel = FakeChannel(guild=None)
        channel.guild = None
        bot = cast(Any, FakeBot(store, channel))
        event = create_event(store, ping_role_ids=(11,))
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)

        assert posted.message_id == 555
        assert channel.sent[0]["content"] is None

    async def test_each_repeat_occurrence_pings_the_roles_again(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            ping_role_ids=(11,),
        )
        first = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, first, BEFORE_START)
        second = store.create_occurrence(
            event.event_id,
            event.start_time + timedelta(days=1),
        )

        await post_occurrence(bot, event, second, BEFORE_START)

        # Every occurrence is its own announcement, so the roles hear about the
        # run that is actually being posted.
        assert [sent["content"] for sent in channel.sent] == [
            "<@&11>",
            "<@&11>",
        ]

    async def test_thread_creation_failure_still_posts_the_event(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        channel.create_thread_error = forbidden_error(50001)

        event, posted = await post_new_event(bot, store)

        assert posted.message_id == 555
        assert posted.thread_id is None

    async def test_a_row_deleted_mid_post_deletes_the_orphaned_message(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        async def cancel_it_mid_flight(**kwargs: Any) -> Any:
            # Someone deletes or cancels the run while the message is being
            # sent, so the row this post belongs to is gone by the time it
            # comes to be recorded.
            message = await FakeChannel.send(channel, **kwargs)
            store.delete_occurrence(occurrence.occurrence_id)
            return message

        channel.send = cancel_it_mid_flight  # type: ignore[method-assign]

        with pytest.raises(ValueError):
            await post_occurrence(bot, event, occurrence, BEFORE_START)

        # Nothing owns the message that was just sent, so leaving it in the
        # channel would strand a post whose buttons point at a run that no
        # longer exists.
        channel.sent[-1]["message"].delete.assert_awaited_once()
        channel.thread.delete.assert_awaited_once()

    async def test_persistence_failure_deletes_the_orphaned_message(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("database is locked")
        )

        with pytest.raises(SQLAlchemyError):
            await post_occurrence(bot, event, occurrence, BEFORE_START)

        # The sent message must be removed so it is not left orphaned, and the
        # occurrence must still look unposted so a retry can re-send cleanly
        # instead of the scheduler adding a duplicate public message. Its
        # thread does not disappear on its own, so it must be deleted too.
        channel.sent[-1]["message"].delete.assert_awaited_once()
        channel.thread.delete.assert_awaited_once()
        stored = store.get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        assert stored.message_id is None
        assert stored.occurrence_id in {
            entry.occurrence_id
            for entry in store.get_unposted_occurrences()
        }


class TestPostingIntoAnExistingForumPost:
    async def post_event_in_post(
        self,
        bot: Any,
        store: EventStore,
        post: FakeForumPost,
    ) -> Any:
        event = create_event(store, channel_id=post.id)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        return event, posted

    async def test_sends_the_event_into_the_post_without_creating_one(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        bot = forum_post_bot(store, post)

        event, posted = await self.post_event_in_post(bot, store, post)

        assert len(post.sent) == 1
        sent = post.sent[0]
        assert sent["embed"].footer.text == f"eventID: {event.event_id}"
        assert sent["view"] is not None
        # The message lives in the post, so the post is both the stored channel
        # (what later edits and deletes address) and the stored thread (where the
        # roster is announced). No thread is opened for the event.
        assert posted.message_id == 606
        assert posted.channel_id == post.id
        assert posted.thread_id == post.id
        assert posted.status is EventStatus.OPEN

    async def test_reopens_an_archived_post_before_sending(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost(archived=True)
        bot = forum_post_bot(store, post)

        await self.post_event_in_post(bot, store, post)

        # Discord refuses messages in an archived post, so a dormant one is
        # reopened rather than the event failing to post.
        assert not post.archived
        assert len(post.sent) == 1

    async def test_a_refused_send_leaves_the_occurrence_unposted(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        post.send_error = forbidden_error(50013)
        bot = forum_post_bot(store, post)
        event = create_event(store, channel_id=post.id)
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        with pytest.raises(discord.HTTPException):
            await post_occurrence(bot, event, occurrence, BEFORE_START)

        stored = store.get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        assert stored.message_id is None
        assert stored.occurrence_id in {
            entry.occurrence_id
            for entry in store.get_unposted_occurrences()
        }

    async def test_persistence_failure_deletes_only_the_message(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        bot = forum_post_bot(store, post)
        event = create_event(store, channel_id=post.id)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("database is locked")
        )

        with pytest.raises(SQLAlchemyError):
            await post_occurrence(bot, event, occurrence, BEFORE_START)

        # The orphaned message goes, but the post it was sent into is not the
        # bot's to delete.
        post.sent[-1]["message"].delete.assert_awaited_once()
        post.delete.assert_not_awaited()

    async def test_refresh_edits_the_message_and_never_renames_the_post(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        bot = forum_post_bot(store, post)
        event, posted = await self.post_event_in_post(bot, store, post)

        status = await refresh_occurrence_message(
            bot,
            event,
            posted,
            START + timedelta(hours=3),
        )

        # The post's name describes whatever the post is for, not this event's
        # status, so it is left alone - and the status still commits.
        assert status is EventStatus.OVER
        post.partial_message.edit.assert_awaited_once()
        post.edit.assert_not_awaited()
        cleared = store.get_occurrence(posted.occurrence_id)
        assert cleared is not None
        assert not cleared.needs_refresh

    async def test_refresh_reopens_an_archived_post(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        bot = forum_post_bot(store, post)
        event, posted = await self.post_event_in_post(bot, store, post)
        post.archived = True

        status = await refresh_occurrence_message(
            bot,
            event,
            posted,
            START + timedelta(hours=3),
        )

        # Discord refuses edits inside an archived post, so it is reopened
        # before the embed edit rather than after it.
        edits = [call.kwargs for call in post.edit.await_args_list]
        assert edits[0]["archived"] is False
        assert not post.archived
        post.partial_message.edit.assert_awaited_once()
        assert status is EventStatus.OVER

    async def test_signup_joins_the_post_and_announces_the_roster_in_it(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        bot = forum_post_bot(store, post)
        event, posted = await self.post_event_in_post(bot, store, post)

        await complete_signup(
            bot,
            event,
            posted,
            11,
            EventRole.QUICKNESS_DPS,
            (EventRole.ALACRITY_HEAL,),
        )
        # Seating the second member flexes the first, which is announced where
        # the event lives: the post stands in for the signup thread.
        await complete_signup(
            bot,
            event,
            posted,
            12,
            EventRole.QUICKNESS_DPS,
            (),
        )
        await remove_signup(bot, event, posted, 12)

        assert post.add_user.await_count == 2
        announcements = [
            entry["content"] for entry in post.sent if entry["content"]
        ]
        assert len(announcements) == 2
        assert "<@11>" in announcements[0]
        assert post.partial_message.edit.await_count == 3

    async def test_signing_out_leaves_the_shared_post_membership_alone(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        bot = forum_post_bot(store, post)
        first_event, first = await self.post_event_in_post(bot, store, post)
        second_event, second = await self.post_event_in_post(bot, store, post)
        await complete_signup(bot, first_event, first, 11, EventRole.DPS, ())
        await complete_signup(bot, second_event, second, 11, EventRole.DPS, ())

        await remove_signup(bot, first_event, first, 11)

        # Both events live in the same post, so its members are not either
        # event's roster. Removing the member here would drop them from the
        # event they are still signed up to - and in a private thread, take away
        # their access to it.
        post.remove_user.assert_not_awaited()
        assert post.add_user.await_count == 2
        assert store.get_signups(second.occurrence_id)[0].discord_user_id == 11

    async def test_signing_out_still_leaves_a_signup_thread(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The thread under a text-channel message belongs to the event, so the
        # roster and the thread membership stay in step there.
        event, posted = await post_new_event(bot, store)
        await complete_signup(bot, event, posted, 11, EventRole.DPS, ())

        await remove_signup(bot, event, posted, 11)

        channel.thread.remove_user.assert_awaited_once()

    async def test_signup_reopens_an_archived_post_before_using_it(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        bot = forum_post_bot(store, post)
        event, posted = await self.post_event_in_post(bot, store, post)
        post.archived = True

        await complete_signup(bot, event, posted, 11, EventRole.DPS, ())

        assert not post.archived
        post.add_user.assert_awaited_once()

    async def test_delete_removes_the_message_but_keeps_the_post(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        bot = forum_post_bot(store, post)
        event, posted = await self.post_event_in_post(bot, store, post)

        deleted = await delete_event_posts(bot, event, [posted])

        # Deleting the post would take everything else in it - and the forum
        # entry itself - along with the event.
        assert deleted == 1
        post.partial_message.delete.assert_awaited_once()
        post.delete.assert_not_awaited()

    async def test_moving_into_a_post_deletes_the_channel_message_and_thread(
        self,
        store: EventStore,
    ) -> None:
        channel = FakeChannel()
        post = FakeForumPost()
        bot = forum_post_bot(store, post, channel)
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        store.add_signup(
            occurrence_id=posted.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=post.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        reposted = await repost_occurrence(bot, moved, posted)
        assert reposted is not None

        assert len(post.sent) == 1
        assert reposted.channel_id == post.id
        assert reposted.thread_id == post.id
        # The signup thread the bot opened in the channel is its own to remove.
        channel.partial_message.delete.assert_awaited_once()
        channel.thread.delete.assert_awaited_once()
        post.add_user.assert_awaited_once()

    async def test_moving_out_of_a_post_leaves_the_post_standing(
        self,
        store: EventStore,
    ) -> None:
        channel = FakeChannel()
        post = FakeForumPost()
        bot = forum_post_bot(store, post, channel)
        event = create_event(store, channel_id=post.id)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        reposted = await repost_occurrence(bot, moved, posted)
        assert reposted is not None

        assert len(channel.sent) == 1
        assert reposted.channel_id == channel.id
        assert reposted.thread_id == channel.thread.id
        post.partial_message.delete.assert_awaited_once()
        post.delete.assert_not_awaited()


class TestPingingAForumPostEventFromAnotherChannel:
    """An event in a forum post pings its roles where they will see them.

    A forum post only notifies the members already following it, so the
    mentions go to the configured channel with a link back to the post.
    """

    async def post_event_in_post(
        self,
        bot: Any,
        store: EventStore,
        post: FakeForumPost,
        ping_role_ids: tuple[int, ...] = (11, 22),
        requirements: str = "",
    ) -> Any:
        event = create_event(
            store,
            channel_id=post.id,
            ping_role_ids=ping_role_ids,
            requirements=requirements,
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        return event, posted

    async def test_the_mentions_go_to_the_channel_and_not_the_post(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        await self.post_event_in_post(bot, store, post)

        # The post carries the event and nothing above it, so nobody is pinged
        # twice for one event.
        assert post.sent[0]["content"] is None
        assert post.sent[0].get("allowed_mentions") is None
        assert len(ping_channel.sent) == 1
        announcement = ping_channel.sent[0]["content"]
        assert announcement is not None
        assert announcement.startswith("<@&11> <@&22>")
        # Only the event's own roles may be notified from there either.
        mentions = ping_channel.sent[0]["allowed_mentions"]
        assert [role.id for role in mentions.roles] == [11, 22]
        assert mentions.everyone is False
        assert mentions.users is False

    async def test_the_announcement_links_to_the_event_message_in_the_post(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        event, posted = await self.post_event_in_post(bot, store, post)

        # The link is what carries the roles back to a post they are not in,
        # so it addresses the event's own message rather than the post.
        assert (
            f"https://discord.com/channels/5678/{post.id}/{posted.message_id}"
            in ping_channel.sent[0]["content"]
        )
        assert event.title in ping_channel.sent[0]["content"]

    async def test_the_announcement_dates_the_run_it_links_to(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        _, posted = await self.post_event_in_post(bot, store, post)

        # A relative Discord timestamp, so every member reads the start in
        # their own locale rather than the bot's.
        assert (
            f"<t:{int(posted.start_time.timestamp())}:R>"
            in ping_channel.sent[0]["content"]
        )

    async def test_the_announcement_carries_the_requirements(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        _, posted = await self.post_event_in_post(
            bot, store, post, requirements="Level 80, exotic gear"
        )

        lines = ping_channel.sent[0]["content"].split("\n")
        assert "📌 **Requirements:** Level 80, exotic gear" in lines
        # The link stays last, so Discord's preview of the post renders below
        # the text rather than splitting it.
        assert lines[-1] == (
            f"https://discord.com/channels/5678/{post.id}/{posted.message_id}"
        )

    async def test_an_event_without_requirements_announces_none(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        await self.post_event_in_post(bot, store, post)

        lines = ping_channel.sent[0]["content"].split("\n")
        assert "📌 **Requirements:** None" in lines

    async def test_an_event_with_no_roles_left_announces_nothing(
        self,
        store: EventStore,
    ) -> None:
        # Nothing to ping means nothing to announce, so the channel does not
        # collect a mentionless announcement per event posted in a post.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        await self.post_event_in_post(bot, store, post, ping_role_ids=())

        assert len(post.sent) == 1
        assert ping_channel.sent == []

    async def test_an_unconfigured_channel_pings_in_the_post(
        self,
        store: EventStore,
    ) -> None:
        # What every event in a post did before the setting existed.
        post = FakeForumPost()
        bot = forum_post_bot(store, post)

        await self.post_event_in_post(bot, store, post)

        assert post.sent[0]["content"] == "<@&11> <@&22>"

    async def test_an_unreadable_channel_falls_back_to_pinging_in_the_post(
        self,
        store: EventStore,
    ) -> None:
        # A channel deleted or hidden since it was set costs the event its
        # audience, not its ping.
        post = FakeForumPost()
        bot = forum_post_bot(store, post)
        bot._config = replace(bot._config, event_ping_channel_id=9999)

        await self.post_event_in_post(bot, store, post)

        assert post.sent[0]["content"] == "<@&11> <@&22>"
        mentions = post.sent[0]["allowed_mentions"]
        assert [role.id for role in mentions.roles] == [11, 22]

    async def test_a_refused_announcement_leaves_the_event_posted(
        self,
        store: EventStore,
    ) -> None:
        # The post is up and its buttons work; raising here would only post it
        # a second time on the next pass.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        ping_channel.send_error = forbidden_error(50013)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        _, posted = await self.post_event_in_post(bot, store, post)

        assert posted.message_id == 606
        assert posted.status is EventStatus.OPEN
        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.message_id == 606

    async def test_the_announcement_is_recorded_against_the_occurrence(
        self,
        store: EventStore,
    ) -> None:
        # Held so the occurrence's own lifecycle can remove it: an
        # announcement is only ever a pointer at the event's message.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        _, posted = await self.post_event_in_post(bot, store, post)

        assert posted.ping_channel_id == ping_channel.id
        assert posted.ping_message_id == 555

    async def test_a_refused_announcement_records_nothing(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        ping_channel.send_error = forbidden_error(50013)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        _, posted = await self.post_event_in_post(bot, store, post)

        # Nothing was sent, so there is nothing for the cleanup to chase.
        assert posted.ping_channel_id is None
        assert posted.ping_message_id is None

    async def test_deleting_the_event_deletes_the_announcement(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)

        await delete_event_posts(bot, event, [posted])

        # The announcement links to the message just deleted, so it goes too.
        ping_channel.partial_message.delete.assert_awaited_once()
        post.partial_message.delete.assert_awaited_once()

    async def test_cancelling_the_occurrence_deletes_the_announcement(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event = create_event(
            store,
            channel_id=post.id,
            repeat_frequency=RepeatFrequency.DAILY,
            ping_role_ids=(11,),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)

        await cancel_occurrence(bot, event, posted, BEFORE_START)

        # The cancelled run's announcement goes with its post; the successor
        # posted in its place sends one of its own.
        assert ping_channel.partial_message.delete.await_count == 1
        assert len(ping_channel.sent) == 2

    async def test_a_dead_ping_channel_still_deletes_the_event_message(
        self,
        store: EventStore,
    ) -> None:
        # The announcement lives in its own channel, so one that has gone must
        # not strand the post it points at.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        del bot._channels[ping_channel.id]

        await delete_event_posts(bot, event, [posted])

        post.partial_message.delete.assert_awaited_once()
        ping_channel.partial_message.delete.assert_not_awaited()

    async def test_moving_the_event_removes_the_old_announcement(
        self,
        store: EventStore,
    ) -> None:
        # Otherwise the ping channel keeps an announcement linking to the
        # message the move deleted, standing beside the new one.
        channel = FakeChannel()
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, channel, ping_channel=ping_channel)
        event = create_event(
            store,
            channel_id=post.id,
            ping_role_ids=(11,),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
            ping_role_ids=event.ping_role_ids,
        )

        reposted = await repost_occurrence(bot, moved, posted)
        assert reposted is not None

        ping_channel.partial_message.delete.assert_awaited_once()
        # The event now lives in a channel, which pings its own roles, so the
        # occurrence carries no announcement to clean up later.
        assert reposted.ping_channel_id is None
        assert reposted.ping_message_id is None
        assert channel.sent[0]["content"] == "<@&11>"

    async def test_moving_between_posts_replaces_the_announcement(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        destination = FakeForumPost(thread_id=902)
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        bot._channels[destination.id] = destination
        event = create_event(
            store,
            channel_id=post.id,
            ping_role_ids=(11,),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=destination.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
            ping_role_ids=event.ping_role_ids,
        )

        reposted = await repost_occurrence(bot, moved, posted)
        assert reposted is not None

        # One announcement removed, one sent, and the row points at the one
        # that is actually standing.
        ping_channel.partial_message.delete.assert_awaited_once()
        assert len(ping_channel.sent) == 2
        assert reposted.ping_channel_id == ping_channel.id
        assert reposted.ping_message_id == 555

    async def test_a_cut_off_send_still_records_the_attempt(
        self,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # A send that hangs, is cancelled, or is cut off by a restart reaches
        # neither the success nor the failure line, so the attempt has to be
        # logged before the await or the delivery leaves no trace at all.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        ping_channel.send_error = asyncio.CancelledError()
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            with pytest.raises(asyncio.CancelledError):
                await self.post_event_in_post(bot, store, post)

        assert "Announcing an event's role pings" in caplog.text
        # Counts and ids only: nothing of the announcement's own text.
        assert "pinged_roles=2" in caplog.text
        assert "Kitty Cleanup" not in caplog.text

    async def test_the_delivered_roles_are_recorded(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)

        _, posted = await self.post_event_in_post(bot, store, post)

        # What the announcement actually said, which a later correction has to
        # keep rather than re-derive.
        assert posted.ping_role_ids == (11, 22)

    async def test_a_correction_keeps_the_roles_that_were_pinged(
        self,
        store: EventStore,
    ) -> None:
        # The regression: a message edit does not notify a mention added to
        # it, so re-rendering from the event's new pick would claim roles that
        # were never alerted and lose the record of who was.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        _, posted = await self.post_event_in_post(bot, store, post)
        repicked = store.update_event(
            event_id=posted.event_id,
            category=EventCategory.FRACTAL,
            title="Kitty Cleanup Deluxe",
            description="Bring food.",
            channel_id=post.id,
            leader_discord_id=42,
            start_time=START,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
            ping_role_ids=(33,),
        )

        await refresh_occurrence_message(
            bot,
            repicked,
            posted,
            BEFORE_START,
            force_thread_rename=True,
        )

        edit = ping_channel.partial_message.edit.await_args
        assert edit is not None
        content = edit.kwargs["content"]
        assert content.startswith("<@&11> <@&22>")
        assert "<@&33>" not in content
        assert [
            role.id for role in edit.kwargs["allowed_mentions"].roles
        ] == [11, 22]
        # The title still gets corrected; only the mentions are held.
        assert "Kitty Cleanup Deluxe" in content

    async def test_a_refused_removal_on_a_move_is_kept_for_another_try(
        self,
        store: EventStore,
    ) -> None:
        # The move claims the announcement columns for the replacement it just
        # sent, so a refusal has to be parked or nothing is left to find the
        # old announcement.
        destination = FakeForumPost(thread_id=902)
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        bot._channels[destination.id] = destination
        event = create_event(store, channel_id=post.id, ping_role_ids=(11,))
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        stale_message_id = posted.ping_message_id
        ping_channel.partial_message.delete = AsyncMock(
            side_effect=forbidden_error(50013)
        )
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=destination.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
            ping_role_ids=event.ping_role_ids,
        )

        reposted = await repost_occurrence(bot, moved, posted)
        assert reposted is not None

        # Read from the row, which is what the retry reads.
        stored = store.get_occurrence(reposted.occurrence_id)
        assert stored is not None
        assert stored.stale_ping_messages == (
            (ping_channel.id, stale_message_id),
        )
        # The replacement is tracked as this occurrence's announcement, so the
        # two are held apart rather than one overwriting the other.
        assert stored.ping_message_id == 555

    async def test_a_second_failed_move_keeps_the_first_leftover_too(
        self,
        store: EventStore,
    ) -> None:
        # The regression: one slot for the removal still owed meant a second
        # refused move overwrote the first, and the announcement it named was
        # left standing with nothing able to find it again. A permission lost
        # in the ping channel refuses every move, so this is the ordinary
        # shape of a second move rather than a rare one.
        destination = FakeForumPost(thread_id=902)
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        bot._channels[destination.id] = destination
        event, posted = await self.post_event_in_post(bot, store, post)
        store.add_occurrence_stale_ping_message(
            posted.occurrence_id,
            ping_channel.id,
            9090,
        )
        ping_channel.partial_message.delete = AsyncMock(
            side_effect=forbidden_error(50013)
        )
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=destination.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
            ping_role_ids=event.ping_role_ids,
        )
        current = store.get_occurrence(posted.occurrence_id)
        assert current is not None

        reposted = await repost_occurrence(bot, moved, current)
        assert reposted is not None

        stored = store.get_occurrence(reposted.occurrence_id)
        assert stored is not None
        # Both are owed: the one this move could not remove, and the one an
        # earlier move already could not.
        assert stored.stale_ping_messages == (
            (ping_channel.id, 9090),
            (ping_channel.id, 555),
        )

    async def test_one_removal_landing_does_not_forget_the_others(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        for message_id in (9090, 9091):
            store.add_occurrence_stale_ping_message(
                posted.occurrence_id,
                ping_channel.id,
                message_id,
            )
        # The first removal lands and the second is refused, so a sweep that
        # cleared the whole note on any success would lose the second.
        ping_channel.partial_message.delete = AsyncMock(
            side_effect=[None, forbidden_error(50013)]
        )
        current = store.get_occurrence(posted.occurrence_id)
        assert current is not None

        await refresh_occurrence_message(bot, event, current, BEFORE_START)

        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.stale_ping_messages == ((ping_channel.id, 9091),)

    async def test_deleting_the_event_tries_every_leftover(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        for message_id in (9090, 9091):
            store.add_occurrence_stale_ping_message(
                posted.occurrence_id,
                ping_channel.id,
                message_id,
            )
        current = store.get_occurrence(posted.occurrence_id)
        assert current is not None

        await delete_event_posts(bot, event, [current])

        # Both leftovers and the occurrence's own announcement.
        assert ping_channel.partial_message.delete.await_count == 3

    async def test_the_kept_removal_is_retried_and_then_forgotten(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        store.add_occurrence_stale_ping_message(
            posted.occurrence_id,
            ping_channel.id,
            9090,
        )
        current = store.get_occurrence(posted.occurrence_id)
        assert current is not None

        await refresh_occurrence_message(bot, event, current, BEFORE_START)

        ping_channel.partial_message.delete.assert_awaited_once()
        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.stale_ping_messages == ()
        # The occurrence's own announcement is untouched by the sweep.
        assert stored.ping_message_id == 555

    async def test_a_kept_removal_survives_a_refusal_on_retry(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        store.add_occurrence_stale_ping_message(
            posted.occurrence_id,
            ping_channel.id,
            9090,
        )
        ping_channel.partial_message.delete = AsyncMock(
            side_effect=forbidden_error(50013)
        )
        current = store.get_occurrence(posted.occurrence_id)
        assert current is not None

        await refresh_occurrence_message(bot, event, current, BEFORE_START)

        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.stale_ping_messages == ((ping_channel.id, 9090),)

    async def test_deleting_the_event_makes_a_last_try_at_the_leftover(
        self,
        store: EventStore,
    ) -> None:
        # The row is about to go, taking the note with it, so this is the last
        # pass that can reach the announcement.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        store.add_occurrence_stale_ping_message(
            posted.occurrence_id,
            ping_channel.id,
            9090,
        )
        current = store.get_occurrence(posted.occurrence_id)
        assert current is not None

        await delete_event_posts(bot, event, [current])

        # Both the leftover and the occurrence's own announcement.
        assert ping_channel.partial_message.delete.await_count == 2

    async def test_an_edit_brings_the_announcement_back_in_line(
        self,
        store: EventStore,
    ) -> None:
        # The regression: the announcement repeats the title and the start,
        # and its link keeps opening the event - so an edit that only touches
        # the embed leaves the members it pinged reading the old details.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        _, posted = await self.post_event_in_post(bot, store, post)
        moved_start = START + timedelta(days=2)
        store.set_occurrence_start_time(posted.occurrence_id, moved_start)
        current = store.get_occurrence(posted.occurrence_id)
        assert current is not None
        stored_event = store.get_event(current.event_id)
        assert stored_event is not None
        renamed = replace(stored_event, title="Kitty Cleanup Deluxe")

        await refresh_occurrence_message(
            bot,
            renamed,
            current,
            BEFORE_START,
            force_thread_rename=True,
        )

        edit = ping_channel.partial_message.edit.await_args
        assert edit is not None
        content = edit.kwargs["content"]
        assert "Kitty Cleanup Deluxe" in content
        assert f"<t:{int(moved_start.timestamp())}:R>" in content
        # The mentions stay restricted to the event's own roles on an edit.
        assert content.startswith("<@&11> <@&22>")
        assert [
            role.id for role in edit.kwargs["allowed_mentions"].roles
        ] == [11, 22]

    async def test_an_edit_corrects_the_announced_requirements(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(
            bot, store, post, requirements="Level 80"
        )

        await refresh_occurrence_message(
            bot,
            replace(event, requirements="Exotic gear"),
            posted,
            BEFORE_START,
            force_thread_rename=True,
        )

        edit = ping_channel.partial_message.edit.await_args
        assert edit is not None
        content = edit.kwargs["content"]
        assert "📌 **Requirements:** Exotic gear" in content
        assert "Level 80" not in content

    async def test_an_ordinary_refresh_leaves_the_announcement_alone(
        self,
        store: EventStore,
    ) -> None:
        # A sign-up changes nothing the announcement carries, so it must not
        # collect an edit for every roster change.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)

        await refresh_occurrence_message(bot, event, posted, BEFORE_START)

        ping_channel.partial_message.edit.assert_not_awaited()

    async def test_an_announcement_deleted_by_hand_is_forgotten(
        self,
        store: EventStore,
    ) -> None:
        # Nothing to correct and nothing to chase later, so the pair goes.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        ping_channel.partial_message.edit = AsyncMock(
            side_effect=not_found_error()
        )

        await refresh_occurrence_message(
            bot,
            event,
            posted,
            BEFORE_START,
            force_thread_rename=True,
        )

        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.ping_channel_id is None
        assert stored.ping_message_id is None

    async def test_a_stale_announcement_does_not_hold_back_the_status(
        self,
        store: EventStore,
    ) -> None:
        # The announcement is a notice already delivered; the event's own
        # message is the record, so a refused edit must not keep retrying.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        ping_channel.partial_message.edit = AsyncMock(
            side_effect=forbidden_error(50013)
        )

        status = await refresh_occurrence_message(
            bot,
            event,
            posted,
            START + timedelta(minutes=90),
        )

        assert status is EventStatus.OVER
        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.status is EventStatus.OVER
        assert not stored.needs_refresh

    async def test_a_deleted_event_message_retires_the_announcement(
        self,
        store: EventStore,
    ) -> None:
        # A message deleted in Discord by hand retires a one-off occurrence
        # out of maintenance, so this is the last pass that will ever look at
        # its announcement.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        post.partial_message.edit = AsyncMock(side_effect=not_found_error())

        status = await refresh_occurrence_message(
            bot,
            event,
            posted,
            BEFORE_START,
        )

        assert status is EventStatus.OVER
        ping_channel.partial_message.delete.assert_awaited_once()
        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.ping_channel_id is None
        assert stored.ping_message_id is None

    async def test_a_refused_retirement_keeps_the_removal_owed(
        self,
        store: EventStore,
    ) -> None:
        # Retiring persists OVER, which takes the occurrence out of the live
        # set, so a refusal left in the pair would never be retried. It moves
        # to the outstanding list instead, which maintenance reads whatever
        # the status - and which deleting the event still works through.
        #
        # The pair cannot carry it: on its own it says nothing about whether
        # the announcement should still be standing, and an occurrence that
        # simply ended keeps its own.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        post.partial_message.edit = AsyncMock(side_effect=not_found_error())
        ping_channel.partial_message.delete = AsyncMock(
            side_effect=forbidden_error(50013)
        )

        await refresh_occurrence_message(bot, event, posted, BEFORE_START)

        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.status is EventStatus.OVER
        assert stored.stale_ping_messages == ((ping_channel.id, 555),)
        assert stored.ping_channel_id is None
        assert stored.ping_message_id is None

    async def test_a_refused_announcement_console_log_redacts_secrets(
        self,
        store: EventStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The refusal carries the Discord response text, which is the
        # secret-bearing content a future change logging the exception would
        # put on the console. Registering the error code as well - a value
        # this line does emit - pins the assertion to this log call: it is
        # this failure that goes through the redacting formatter, not merely
        # some other line in the run.
        secret = "sk-live-not-a-real-token"
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        ping_channel.send_error = discord.Forbidden(
            cast(Any, SimpleNamespace(status=403, reason="Forbidden")),
            {"code": 50013, "message": f"Missing Access for {secret}"},
        )
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        root_logger = logging.getLogger()
        app_logger = logging.getLogger("gw2bot")
        previous_handlers = list(root_logger.handlers)
        previous_root_level = root_logger.level
        previous_app_level = app_logger.level
        try:
            configure_logging(True, SecretRegistry((secret, "50013")))

            await self.post_event_in_post(bot, store, post)

            console = capsys.readouterr().err
        finally:
            for handler in list(root_logger.handlers):
                root_logger.removeHandler(handler)
                handler.close()
            for handler in previous_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(previous_root_level)
            app_logger.setLevel(previous_app_level)

        assert "Could not announce an event's role pings" in console
        # The formatter is in this log call's path: the one value it emits
        # that was registered comes out redacted.
        assert "code=[REDACTED]" in console
        # Nothing of the refusal's own text reaches the console.
        assert secret not in console
        assert "Missing Access" not in console
        # Nor does the content that was refused.
        assert "Kitty Cleanup" not in console
        # What it does say is the sanitized failure.
        assert "reason=missing_permissions" in console

    async def test_a_refused_sweep_console_log_redacts_secrets(
        self,
        store: EventStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The sweep is its own path through the logs - it names how many
        # removals are still owed and reports each refusal - so it gets its
        # own proof that the refusal's Discord response text cannot reach the
        # console. The error code is registered as well to pin the assertion
        # to this failure rather than some other line in the run.
        secret = "sk-live-not-a-real-token"
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event, posted = await self.post_event_in_post(bot, store, post)
        store.add_occurrence_stale_ping_message(
            posted.occurrence_id,
            ping_channel.id,
            9090,
        )
        ping_channel.partial_message.delete = AsyncMock(
            side_effect=discord.Forbidden(
                cast(Any, SimpleNamespace(status=403, reason="Forbidden")),
                {"code": 50013, "message": f"Missing Access for {secret}"},
            )
        )
        current = store.get_occurrence(posted.occurrence_id)
        assert current is not None
        root_logger = logging.getLogger()
        app_logger = logging.getLogger("gw2bot")
        previous_handlers = list(root_logger.handlers)
        previous_root_level = root_logger.level
        previous_app_level = app_logger.level
        try:
            configure_logging(True, SecretRegistry((secret, "50013")))

            await sweep_stale_announcement(bot, current)

            console = capsys.readouterr().err
        finally:
            for handler in list(root_logger.handlers):
                root_logger.removeHandler(handler)
                handler.close()
            for handler in previous_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(previous_root_level)
            app_logger.setLevel(previous_app_level)

        # The retry is traceable: how many are owed, and what the refusal was.
        assert "Retrying leftover event ping announcements" in console
        assert "outstanding=1" in console
        assert "Could not delete an event's ping announcement" in console
        assert "reason=missing_permissions" in console
        # The formatter is in this log call's path.
        assert "code=[REDACTED]" in console
        # Nothing of the refusal's own text reaches the console.
        assert secret not in console
        assert "Missing Access" not in console
        # Nor does the event content the sweep had in hand.
        assert "Kitty Cleanup" not in console
        # The removal is still owed, so it is tried again.
        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.stale_ping_messages == ((ping_channel.id, 9090),)

    async def test_a_failed_write_announces_nothing(
        self,
        store: EventStore,
    ) -> None:
        # The recovery deletes the message the announcement would link to, so
        # the announcement must not have gone out ahead of it.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        store.set_occurrence_message = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("database is locked")
        )
        event = create_event(store, channel_id=post.id, ping_role_ids=(11,))
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        with pytest.raises(SQLAlchemyError):
            await post_occurrence(bot, event, occurrence, BEFORE_START)

        assert ping_channel.sent == []

    async def test_an_unrecordable_announcement_is_taken_back(
        self,
        store: EventStore,
    ) -> None:
        # An announcement the row cannot hold is one no later move,
        # cancellation or delete can reach: it would sit in the ping channel
        # linking to a message those paths remove, with nothing left to find
        # it. This is the only moment it is still in hand.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        store.set_occurrence_ping_message = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("database is locked")
        )
        event = create_event(store, channel_id=post.id, ping_role_ids=(11,))
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)

        # The announcement did go out - the ping cannot be taken back - and it
        # is the message that is removed again.
        assert len(ping_channel.sent) == 1
        ping_channel.partial_message.delete.assert_awaited_once()
        # The event itself is unaffected: the post is up and the occurrence is
        # posted, because a ping is never worth failing the event over.
        assert posted.message_id == 606
        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.ping_channel_id is None
        assert stored.ping_message_id is None

    async def test_a_withdrawal_discord_refuses_leaves_the_announcement(
        self,
        store: EventStore,
    ) -> None:
        # Nothing more can be done: the row would not take the note and
        # Discord will not take the message, so the announcement stands. The
        # posting still succeeds rather than costing the event its post.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        store.set_occurrence_ping_message = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("database is locked")
        )
        ping_channel.partial_message.delete = AsyncMock(
            side_effect=forbidden_error(50013)
        )
        event = create_event(store, channel_id=post.id, ping_role_ids=(11,))
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)

        assert posted.message_id == 606
        ping_channel.partial_message.delete.assert_awaited_once()

    async def test_the_withdrawal_is_traceable_without_event_content(
        self,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        store.set_occurrence_ping_message = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("database is locked")
        )
        title = "SECRET EVENT TITLE"
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title=title,
            description="SECRET EVENT DESCRIPTION",
            channel_id=post.id,
            leader_discord_id=42,
            start_time=START,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
            ping_role_ids=(11,),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        with caplog.at_level("DEBUG", logger="gw2bot.events.posting"):
            await post_occurrence(bot, event, occurrence, BEFORE_START)

        # The reason the announcement went and came back is on the record,
        # with the error's type rather than its text.
        assert "Could not record an event's ping announcement" in caplog.text
        assert "error_type=SQLAlchemyError" in caplog.text
        # The two facts stay apart: the roles were pinged, and the link was
        # then taken back.
        assert "pinged_from_channel=True" in caplog.text
        assert "announcement_withdrawn=True" in caplog.text
        assert title not in caplog.text
        assert "database is locked" not in caplog.text

    async def test_an_event_in_a_channel_still_pings_in_the_channel(
        self,
        store: EventStore,
    ) -> None:
        # The setting answers only for a forum post: a channel post already
        # reaches everyone who can read the channel.
        channel = FakeChannel()
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, channel, ping_channel=ping_channel)
        event = create_event(store, ping_role_ids=(11,))
        occurrence = store.create_occurrence(event.event_id, event.start_time)

        await post_occurrence(bot, event, occurrence, BEFORE_START)

        assert channel.sent[0]["content"] == "<@&11>"
        assert ping_channel.sent == []

    async def test_each_repeat_occurrence_announces_itself(
        self,
        store: EventStore,
    ) -> None:
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        event = create_event(
            store,
            channel_id=post.id,
            repeat_frequency=RepeatFrequency.DAILY,
            ping_role_ids=(11,),
        )
        first = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, first, BEFORE_START)
        second = store.create_occurrence(
            event.event_id,
            event.start_time + timedelta(days=1),
        )

        await post_occurrence(bot, event, second, BEFORE_START)

        # Every occurrence is its own announcement, so the roles hear about
        # the run that is actually being posted.
        assert len(ping_channel.sent) == 2
        assert all(
            sent["content"].startswith("<@&11>") for sent in ping_channel.sent
        )


class TestCompleteSignup:
    async def test_assigns_role_updates_thread_and_message(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)

        signup = await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (EventRole.DPS,),
        )

        assert not signup.waitlisted
        assert signup.assigned_role is EventRole.QUICKNESS_HEAL
        channel.thread.add_user.assert_awaited_once()
        channel.partial_message.edit.assert_awaited()

    async def test_boon_capacity_forces_flex_or_waitlist(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (),
        )

        # Quickness is full (1/1 for fractals); the flex role is used.
        flexed = await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_HEAL,
            (EventRole.ALACRITY_HEAL,),
        )
        assert flexed.assigned_role is EventRole.ALACRITY_HEAL

        # Quickness and healers are both full; no flex fits, so waitlist.
        waitlisted = await complete_signup(
            bot,
            event,
            occurrence,
            13,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        assert waitlisted.waitlisted
        assert waitlisted.assigned_role is None

    async def test_wvw_signs_up_without_roles_and_waitlists_beyond_capacity(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.WVW,
        )
        for user_id in range(1, 51):
            signup = await complete_signup(
                bot,
                event,
                occurrence,
                user_id,
                None,
                (),
            )
            assert not signup.waitlisted

        overflow = await complete_signup(bot, event, occurrence, 51, None, ())

        assert overflow.waitlisted

    async def test_open_world_signs_up_without_roles_like_wvw(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.OPEN_WORLD,
        )
        for user_id in range(1, 51):
            signup = await complete_signup(
                bot,
                event,
                occurrence,
                user_id,
                None,
                (),
            )
            assert not signup.waitlisted
            assert signup.assigned_role is None

        overflow = await complete_signup(bot, event, occurrence, 51, None, ())

        assert overflow.waitlisted

    async def test_general_seats_everyone_without_a_cap(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.GENERAL,
        )
        # Past the 50 seats WvW and Open World stop at: General has no cap, so
        # every one of these is seated rather than waitlisted.
        for user_id in range(1, 61):
            signup = await complete_signup(
                bot,
                event,
                occurrence,
                user_id,
                None,
                (),
            )
            assert not signup.waitlisted
            assert signup.assigned_role is None

        signups = store.get_signups(occurrence.occurrence_id)
        assert len(signups) == 60
        assert not any(signup.waitlisted for signup in signups)
        # An uncapped roster never fills, so the status stays OPEN.
        assert not is_roster_full(event.capacity, signups)
        assert occurrence_status(event, occurrence, signups) is (
            EventStatus.OPEN
        )

    async def test_a_custom_cap_waitlists_beyond_its_own_size(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.OPEN_WORLD,
            max_participants=3,
        )
        for user_id in range(1, 4):
            signup = await complete_signup(
                bot,
                event,
                occurrence,
                user_id,
                None,
                (),
            )
            assert not signup.waitlisted

        overflow = await complete_signup(bot, event, occurrence, 4, None, ())

        # The commander's cap, not the category's fifty seats, fills it.
        assert overflow.waitlisted
        signups = store.get_signups(occurrence.occurrence_id)
        assert is_roster_full(event.capacity, signups)

    async def test_a_cap_of_zero_seats_everyone(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.WVW,
            max_participants=0,
        )
        # Past the fifty seats a World vs. World event stops at by default.
        for user_id in range(1, 61):
            signup = await complete_signup(
                bot,
                event,
                occurrence,
                user_id,
                None,
                (),
            )
            assert not signup.waitlisted

        signups = store.get_signups(occurrence.occurrence_id)
        assert not is_roster_full(event.capacity, signups)

    async def test_instanced_event_requires_a_role(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)

        with pytest.raises(ValueError, match="requires picking a role"):
            await complete_signup(bot, event, occurrence, 11, None, ())

    async def test_signup_after_event_ends_is_rejected(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        after_end = START + timedelta(hours=3)

        # A view left open until after the event ends must not be able to
        # mutate the historical roster on a late click.
        with pytest.raises(ValueError, match="already ended"):
            await complete_signup(
                bot,
                event,
                occurrence,
                11,
                EventRole.DPS,
                (),
                now=after_end,
            )

        assert store.get_signups(occurrence.occurrence_id) == []
        channel.thread.add_user.assert_not_awaited()

    async def test_full_event_status_becomes_full(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        roster = [
            (11, EventRole.QUICKNESS_HEAL),
            (12, EventRole.ALACRITY_DPS),
            (13, EventRole.DPS),
            (14, EventRole.DPS),
            (15, EventRole.DPS),
        ]
        for user_id, role in roster:
            await complete_signup(bot, event, occurrence, user_id, role, ())

        updated = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None
        signups = store.get_signups(occurrence.occurrence_id)
        assert occurrence_status(
            event,
            updated,
            signups,
            BEFORE_START,
        ) is EventStatus.FULL

    async def test_pvp_seats_four_dps_and_one_support(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.PVP,
        )
        for user_id in range(11, 15):
            seated = await complete_signup(
                bot, event, occurrence, user_id, EventRole.DPS, ()
            )
            assert seated.assigned_role is EventRole.DPS

        # The DPS seats are gone, so a DPS willing to support takes the
        # support seat, which asks for no boon.
        flexed = await complete_signup(
            bot,
            event,
            occurrence,
            15,
            EventRole.DPS,
            (EventRole.SUPPORT,),
        )
        assert flexed.assigned_role is EventRole.SUPPORT

        updated = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None
        signups = store.get_signups(occurrence.occurrence_id)
        assert occurrence_status(
            event,
            updated,
            signups,
            BEFORE_START,
        ) is EventStatus.FULL

        waitlisted = await complete_signup(
            bot,
            event,
            occurrence,
            16,
            EventRole.SUPPORT,
            (),
        )
        assert waitlisted.waitlisted
        assert waitlisted.assigned_role is None


class TestRemoveSignup:
    async def test_removes_signup_and_promotes_fitting_waitlisted_user(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        # Healer slot is full, so this signup lands on the waitlist.
        waitlisted = await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.ALACRITY_HEAL,
            (),
        )
        assert waitlisted.waitlisted

        removed, update = await remove_signup(bot, event, occurrence, 11)

        assert removed is not None
        assert len(update.promoted) == 1
        promoted = update.promoted[0]
        assert promoted.discord_user_id == 12
        assert not promoted.waitlisted
        assert promoted.assigned_role is EventRole.ALACRITY_HEAL
        stored = store.get_signup(occurrence.occurrence_id, 12)
        assert stored is not None
        assert not stored.waitlisted
        assert stored.assigned_role is EventRole.ALACRITY_HEAL
        channel.thread.remove_user.assert_awaited_once()

    async def test_promotion_respects_boon_capacity(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        for user_id, role in (
            (12, EventRole.ALACRITY_DPS),
            (13, EventRole.DPS),
            (14, EventRole.DPS),
            (15, EventRole.DPS),
        ):
            await complete_signup(bot, event, occurrence, user_id, role, ())
        # Quickness provider exists, so a quickness-only candidate cannot
        # be promoted into the freed pure-DPS slot.
        quickness_candidate = await complete_signup(
            bot,
            event,
            occurrence,
            16,
            EventRole.QUICKNESS_DPS,
            (),
        )
        dps_candidate = await complete_signup(
            bot,
            event,
            occurrence,
            17,
            EventRole.DPS,
            (),
        )
        assert quickness_candidate.waitlisted
        assert dps_candidate.waitlisted

        removed, update = await remove_signup(bot, event, occurrence, 13)

        assert removed is not None
        # The earlier waitlisted quickness candidate is skipped, not blocking:
        # promotion goes to the first waitlisted member who actually fits.
        assert [
            signup.discord_user_id for signup in update.promoted
        ] == [17]
        still_waitlisted = store.get_signup(occurrence.occurrence_id, 16)
        assert still_waitlisted is not None
        assert still_waitlisted.waitlisted

    async def test_removing_unknown_signup_returns_none(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)

        removed, update = await remove_signup(bot, event, occurrence, 99)

        assert removed is None
        assert not update.has_changes


class TestCompleteSignupReshuffle:
    async def test_five_step_scenario_reshuffles_seated_flexers(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)

        def seats() -> dict[int, EventRole | None]:
            return {
                signup.discord_user_id: signup.assigned_role
                for signup in store.get_signups(occurrence.occurrence_id)
                if not signup.waitlisted
            }

        first = await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (
                EventRole.ALACRITY_HEAL,
                EventRole.QUICKNESS_HEAL,
                EventRole.DPS,
            ),
        )
        assert first.assigned_role is EventRole.QUICKNESS_DPS

        # A rigid Quickness DPS arrives: instead of waitlisting them, the
        # seated flexer is moved aside into the alacrity heal seat.
        second = await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_DPS,
            (),
        )
        assert second.assigned_role is EventRole.QUICKNESS_DPS
        assert seats()[11] is EventRole.ALACRITY_HEAL

        # Seniority: the earlier flexer keeps the alacrity seat, so the later
        # Alacrity DPS lands on their flex instead.
        third = await complete_signup(
            bot,
            event,
            occurrence,
            13,
            EventRole.ALACRITY_DPS,
            (EventRole.DPS,),
        )
        assert third.assigned_role is EventRole.DPS
        assert seats()[11] is EventRole.ALACRITY_HEAL

        # A rigid Alacrity Heal claims the heal seat; the flexer moves again.
        fourth = await complete_signup(
            bot,
            event,
            occurrence,
            14,
            EventRole.ALACRITY_HEAL,
            (),
        )
        assert fourth.assigned_role is EventRole.ALACRITY_HEAL
        assert seats()[11] is EventRole.DPS

        fifth = await complete_signup(
            bot,
            event,
            occurrence,
            15,
            EventRole.DPS,
            (),
        )
        assert fifth.assigned_role is EventRole.DPS

        signups = store.get_signups(occurrence.occurrence_id)
        assert not any(signup.waitlisted for signup in signups)
        assert is_roster_full(event.capacity, signups)
        assert seats() == {
            11: EventRole.DPS,
            12: EventRole.QUICKNESS_DPS,
            13: EventRole.DPS,
            14: EventRole.ALACRITY_HEAL,
            15: EventRole.DPS,
        }
        updated = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None
        assert (
            occurrence_status(event, updated, signups, BEFORE_START)
            is EventStatus.FULL
        )

    async def test_reshuffle_sends_one_batched_thread_ping(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (EventRole.ALACRITY_HEAL,),
        )
        channel.thread.send.assert_not_awaited()

        await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_DPS,
            (),
        )

        channel.thread.send.assert_awaited_once()
        send = channel.thread.send.await_args
        assert send is not None
        content = send.args[0]
        assert "<@11>" in content
        assert EventRole.QUICKNESS_DPS.value in content
        assert EventRole.ALACRITY_HEAL.value in content
        # The newcomer learns their seat from the signup summary; only the
        # members who were moved are pinged.
        assert "<@12>" not in content

    async def test_signup_that_would_unseat_someone_is_waitlisted(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        seated = await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        assert not seated.waitlisted

        overflow = await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.ALACRITY_HEAL,
            (),
        )

        # The seated rigid healer is never unseated for a better fit; the
        # newcomer waits instead and nothing about the roster is announced.
        assert overflow.waitlisted
        assert overflow.assigned_role is None
        stored = store.get_signup(occurrence.occurrence_id, 11)
        assert stored is not None
        assert not stored.waitlisted
        assert stored.assigned_role is EventRole.QUICKNESS_HEAL
        channel.thread.send.assert_not_awaited()

    async def test_ping_failure_does_not_fail_the_signup(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        channel.thread.send = AsyncMock(side_effect=forbidden_error(50001))
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (EventRole.DPS,),
        )

        signup = await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_DPS,
            (),
        )

        assert not signup.waitlisted
        moved = store.get_signup(occurrence.occurrence_id, 11)
        assert moved is not None
        assert moved.assigned_role is EventRole.DPS
        # The public embed refresh still runs after the failed ping.
        channel.partial_message.edit.assert_awaited()


class TestPruneDepartedSignups:
    async def seat_pair(self, bot: Any, store: EventStore) -> Any:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        await complete_signup(bot, event, occurrence, 12, EventRole.DPS, ())
        return event, occurrence

    def test_only_a_confirmed_departure_counts(self) -> None:
        signups = [
            make_signup(11, EventRole.DPS),
            make_signup(12, EventRole.DPS),
            make_signup(13, EventRole.DPS),
        ]
        memberships = {
            11: GuildMembership("Present", True),
            12: GuildMembership("Gone", False),
            # Discord could not be reached for this one, which proves nothing.
            13: GuildMembership(None, None),
        }

        assert departed_roster_members(signups, memberships) == [12]

    def test_a_member_with_no_lookup_at_all_keeps_their_seat(self) -> None:
        signups = [make_signup(11, EventRole.DPS)]

        assert departed_roster_members(signups, {}) == []

    async def test_removes_departed_members_and_promotes_the_waitlist(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        waitlisted = await complete_signup(
            bot, event, occurrence, 12, EventRole.ALACRITY_HEAL, ()
        )
        assert waitlisted.waitlisted

        removed, update = await prune_departed_signups(
            bot,
            event,
            occurrence,
            {
                11: GuildMembership("Gone", False),
                12: GuildMembership("Present", True),
            },
        )

        assert removed == [11]
        # The freed seat goes to the waitlist exactly as a leader's own
        # removal would hand it over.
        assert [signup.discord_user_id for signup in update.promoted] == [12]
        assert store.get_signup(occurrence.occurrence_id, 11) is None
        promoted = store.get_signup(occurrence.occurrence_id, 12)
        assert promoted is not None
        assert not promoted.waitlisted

    async def test_keeps_members_whose_lookup_failed(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.seat_pair(bot, store)

        removed, update = await prune_departed_signups(
            bot,
            event,
            occurrence,
            {
                11: GuildMembership(None, None),
                12: GuildMembership("Present", True),
            },
        )

        assert removed == []
        assert not update.has_changes
        assert len(store.get_signups(occurrence.occurrence_id)) == 2

    async def test_disables_auto_signup_for_a_departed_member(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # Left alone, automatic sign-up would seat them again on the series'
        # next occurrence, undoing the prune every week.
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        await complete_signup(bot, event, occurrence, 11, EventRole.DPS, ())
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        removed, _ = await prune_departed_signups(
            bot,
            event,
            occurrence,
            {11: GuildMembership("Gone", False)},
        )

        assert removed == [11]
        auto = store.get_auto_signup(event.event_id, 11)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.NO

    async def test_stops_when_the_event_ends_partway_through(
        self,
        bot: Any,
        store: EventStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Each removal awaits Discord I/O, so a long roster of departures can
        # cross the event's end mid-loop. Everything after that point would be
        # a removal - and a waitlist promotion - landing on a finished roster.
        event, occurrence = await post_new_event(bot, store)
        for user_id in (11, 12, 13):
            await complete_signup(
                bot, event, occurrence, user_id, EventRole.DPS, ()
            )
        real_remove = posting.remove_signup
        ended = False

        async def remove_then_end(*args: Any, **kwargs: Any) -> Any:
            nonlocal ended
            result = await real_remove(*args, **kwargs)
            if not ended:
                # The first removal is the one the clock catches up with.
                ended = True
                store.set_occurrence_start_time(
                    occurrence.occurrence_id,
                    datetime.now(UTC)
                    - timedelta(minutes=event.duration_minutes + 1),
                )
            return result

        monkeypatch.setattr(posting_roster, "remove_signup", remove_then_end)

        removed, _ = await prune_departed_signups(
            bot,
            event,
            occurrence,
            {
                user_id: GuildMembership(f"Gone {user_id}", False)
                for user_id in (11, 12, 13)
            },
        )

        # Only the removal that ran before the event ended went through; the
        # rest keep their rows for the next edit to deal with.
        assert removed == [11]
        remaining = {
            signup.discord_user_id
            for signup in store.get_signups(occurrence.occurrence_id)
        }
        assert remaining == {12, 13}

    async def test_stops_when_the_occurrence_is_retired_partway_through(
        self,
        bot: Any,
        store: EventStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The same guard covers the row disappearing outright - a deleted event
        # or a pruned superseded occurrence - rather than only the clock.
        event, occurrence = await post_new_event(bot, store)
        for user_id in (11, 12):
            await complete_signup(
                bot, event, occurrence, user_id, EventRole.DPS, ()
            )
        real_remove = posting.remove_signup
        dropped = False

        async def remove_then_delete(*args: Any, **kwargs: Any) -> Any:
            nonlocal dropped
            result = await real_remove(*args, **kwargs)
            if not dropped:
                dropped = True
                store.delete_event(event.event_id)
            return result

        monkeypatch.setattr(posting_roster, "remove_signup", remove_then_delete)

        removed, _ = await prune_departed_signups(
            bot,
            event,
            occurrence,
            {
                11: GuildMembership("Gone", False),
                12: GuildMembership("Gone too", False),
            },
        )

        assert removed == [11]

    async def test_leaves_a_finished_occurrence_alone(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # A finished roster is history: removing from it would promote someone
        # into a run that is already over, and the refresh behind that can
        # persist OVER without seeding the series' next occurrence.
        event, occurrence = await self.seat_pair(bot, store)
        store.set_occurrence_start_time(
            occurrence.occurrence_id,
            datetime.now(UTC) - timedelta(minutes=event.duration_minutes + 1),
        )
        finished = store.get_occurrence(occurrence.occurrence_id)
        assert finished is not None

        removed, _ = await prune_departed_signups(
            bot,
            event,
            finished,
            {11: GuildMembership("Gone", False)},
        )

        assert removed == []
        assert store.get_signup(finished.occurrence_id, 11) is not None


class TestCheckRosterMembership:
    """The roster is re-checked whenever it changes and before it is posted.

    The bot runs without the members intent, so nothing tells it that a member
    left: their seat stands, the waitlist behind it is blocked, and an
    automatic sign-up seats them again on the next occurrence. Every test here
    starts with a roster built while the bot could not reach a server - so the
    checks skipped and said nothing - and then hands it one.
    """

    async def fill_fractal(self, bot: Any, store: EventStore) -> Any:
        # Five seats: one healer, four DPS, one quickness and one alacrity.
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        await complete_signup(
            bot, event, occurrence, 12, EventRole.ALACRITY_DPS, ()
        )
        for user_id in (13, 14, 15):
            await complete_signup(
                bot, event, occurrence, user_id, EventRole.DPS, ()
            )
        return event, occurrence

    async def test_a_signup_takes_the_seat_of_a_member_who_left(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 14, 15, 16)}
        )

        signup = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )

        # The roster only looked full: the DPS seat 13 was holding is not
        # really taken, so the newcomer takes it rather than the waitlist.
        assert not signup.waitlisted
        assert signup.assigned_role is EventRole.DPS
        assert store.get_signup(occurrence.occurrence_id, 13) is None

    async def test_a_sign_out_never_promotes_a_member_who_left(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        gone = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        waiting = await complete_signup(
            bot, event, occurrence, 17, EventRole.DPS, ()
        )
        assert gone.waitlisted
        assert waiting.waitlisted
        bot.guild = FakeGuild(
            {
                user_id: f"User {user_id}"
                for user_id in (11, 12, 13, 14, 15, 17)
            }
        )

        await remove_signup(bot, event, occurrence, 15)

        # The check runs before the seat is freed, so the queue it is handed
        # to no longer holds the member who left.
        assert store.get_signup(occurrence.occurrence_id, 16) is None
        promoted = store.get_signup(occurrence.occurrence_id, 17)
        assert promoted is not None
        assert not promoted.waitlisted

    async def test_a_signup_edit_is_judged_against_who_is_still_here(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 13, 14, 15)}
        )

        result = await apply_signup_edit(
            bot,
            event,
            occurrence,
            13,
            EventRole.QUICKNESS_HEAL,
            (),
        )

        # The healer seat 11 was holding is free once they go, so the edit
        # keeps its member seated instead of offering them the waitlist over
        # a seat nobody holds.
        assert result.signup is not None
        assert not result.signup.waitlisted
        assert result.signup.assigned_role is EventRole.QUICKNESS_HEAL
        assert store.get_signup(occurrence.occurrence_id, 11) is None

    async def test_a_posted_successor_drops_auto_signups_who_left(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # What _create_next_occurrence leaves behind: a pending occurrence
        # whose roster came entirely from the automatic sign-ups of the run
        # before it, and which nothing has looked at since.
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        pending = store.create_occurrence(event.event_id, START)
        for user_id in (11, 12):
            store.add_signup(
                occurrence_id=pending.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        bot.guild = FakeGuild({12: "User 12"})

        posted = await post_pending_occurrence(
            bot, event, pending, BEFORE_START
        )

        assert posted is not None
        assert [
            signup.discord_user_id
            for signup in store.get_signups(pending.occurrence_id)
        ] == [12]
        # The removal refreshes the post it has just gone out on, so the
        # embed left standing describes the members who are really there -
        # and only they are subscribed to the thread it opened.
        assert channel.partial_message.edit.await_args is not None
        embed = channel.partial_message.edit.await_args.kwargs["embed"]
        rendered = "\n".join(
            field.value for field in embed.fields if field.value
        )
        assert "<@11>" not in rendered
        assert "<@12>" in rendered
        assert channel.thread.add_user.await_count == 1

    async def test_a_repost_leaves_a_departed_member_behind(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        for user_id in (11, 12):
            store.add_signup(
                occurrence_id=posted.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        bot.guild = FakeGuild({12: "User 12"})

        await repost_occurrence(bot, moved, posted)

        # The roster carries over to the new post, so a member who left would
        # be carried with it and added to a thread they cannot read.
        assert [
            signup.discord_user_id
            for signup in store.get_signups(posted.occurrence_id)
        ] == [12]
        assert new_channel.thread.add_user.await_count == 1

    async def test_a_prune_that_fails_partway_seats_from_what_it_freed(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15, 16)}
        )
        real_remove = store.remove_signup
        removals = 0

        def fail_after_the_first(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            # Each removal is its own transaction, so the store keeps the ones
            # that landed before this one refuses.
            nonlocal removals
            removals += 1
            if removals > 1:
                raise SQLAlchemyError("boom")
            return real_remove(occurrence_id, discord_user_id)

        store.remove_signup = (  # type: ignore[method-assign]
            fail_after_the_first
        )

        signup = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )

        assert store.get_signup(occurrence.occurrence_id, 11) is None
        assert store.get_signup(occurrence.occurrence_id, 13) is not None
        # The check reports nothing removed, because it could not finish - but
        # the healer seat 11 held is already gone. Seating against the roster
        # read before the check would waitlist this member over it.
        assert not signup.waitlisted
        assert signup.assigned_role is EventRole.QUICKNESS_HEAL

    def end_the_run_mid_lookup(
        self,
        bot: Any,
        store: EventStore,
        event: Any,
        occurrence: Any,
        members: dict[int, str],
    ) -> None:
        """Hand the bot a server whose lookups outlast the run.

        The membership round is Discord I/O, so a sign-up that started just
        before an occurrence's end can finish after it - which is the window
        the check itself opened.
        """
        guild = FakeGuild(members)
        real_fetch = guild.fetch_member

        async def fetch_and_end_the_run(user_id: int) -> Any:
            store.set_occurrence_start_time(
                occurrence.occurrence_id,
                datetime.now(UTC)
                - timedelta(minutes=event.duration_minutes + 1),
            )
            return await real_fetch(user_id)

        guild.fetch_member = (  # type: ignore[method-assign]
            fetch_and_end_the_run
        )
        bot.guild = guild

    async def test_a_signup_is_refused_when_the_run_ends_mid_check(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        self.end_the_run_mid_lookup(
            bot,
            store,
            event,
            occurrence,
            {11: "User 11", 12: "User 12"},
        )

        with pytest.raises(ValueError, match="already ended"):
            await complete_signup(
                bot, event, occurrence, 12, EventRole.ALACRITY_DPS, ()
            )

        # Seating them would have mutated a historical roster and refreshed a
        # post nobody is coming back to.
        assert store.get_signup(occurrence.occurrence_id, 12) is None

    async def test_an_edit_is_refused_when_the_run_ends_mid_check(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        self.end_the_run_mid_lookup(
            bot,
            store,
            event,
            occurrence,
            {11: "User 11"},
        )

        with pytest.raises(ValueError, match="already ended"):
            await apply_signup_edit(
                bot,
                event,
                occurrence,
                11,
                EventRole.ALACRITY_HEAL,
                (),
            )

        stored = store.get_signup(occurrence.occurrence_id, 11)
        assert stored is not None
        assert stored.role is EventRole.QUICKNESS_HEAL

    async def test_a_repost_folds_the_moves_own_announcement_in(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        for user_id in (11, 12):
            store.add_signup(
                occurrence_id=posted.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        bot.guild = FakeGuild({12: "User 12"})
        # What a category change re-seated, computed before the move and held
        # back because the move deletes the thread it would have announced in.
        deferred = RosterUpdate(
            reassigned=(
                RoleChange(11, EventRole.DPS, EventRole.QUICKNESS_DPS),
                RoleChange(12, EventRole.DPS, EventRole.ALACRITY_DPS),
            )
        )

        await repost_occurrence(bot, moved, posted, deferred)

        # One announcement in the new thread, and nothing in it about the
        # member the move's own roster check took off.
        assert new_channel.thread.send.await_count == 1
        assert new_channel.thread.send.await_args is not None
        content = new_channel.thread.send.await_args.args[0]
        assert "<@11>" not in content
        assert "<@12>" in content

    async def test_a_confirmed_waitlist_edit_checks_again(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        bot.guild = FakeGuild(
            {
                user_id: f"User {user_id}"
                for user_id in (11, 12, 13, 14, 15)
            }
        )
        # The healer seat 11 holds is what blocks this edit, so the member is
        # offered the waitlist - and that call has just checked the roster.
        offered = await apply_signup_edit(
            bot,
            event,
            occurrence,
            13,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        assert offered.needs_waitlist_confirmation
        # 11 leaves while the confirmation sits open.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 13, 14, 15)}
        )

        result = await apply_signup_edit(
            bot,
            event,
            occurrence,
            13,
            EventRole.QUICKNESS_HEAL,
            (),
            allow_waitlist=True,
        )

        # Answering the confirmation from its own offer's check would drop
        # this member behind a seat whose holder is gone.
        assert store.get_signup(occurrence.occurrence_id, 11) is None
        assert result.signup is not None
        assert not result.signup.waitlisted
        assert result.signup.assigned_role is EventRole.QUICKNESS_HEAL

    async def test_a_post_subscribes_the_roster_before_it_pings_them(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        pending = store.create_occurrence(event.event_id, START)
        # Seeded from the previous run: 11 has left, and 12 is waiting for the
        # seat they hold.
        store.add_signup(
            occurrence_id=pending.occurrence_id,
            discord_user_id=11,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=pending.occurrence_id,
            discord_user_id=12,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )
        bot.guild = FakeGuild({12: "User 12"})
        order: list[str] = []

        async def record_add(_member: Any) -> None:
            order.append("add")

        async def record_send(_content: Any) -> None:
            order.append("send")

        channel.thread.add_user = AsyncMock(side_effect=record_add)
        channel.thread.send = AsyncMock(side_effect=record_send)

        await post_pending_occurrence(bot, event, pending, BEFORE_START)

        promoted = store.get_signup(pending.occurrence_id, 12)
        assert promoted is not None
        assert not promoted.waitlisted
        # The thread was opened moments ago with nobody in it, so a promotion
        # sent before the subscription reaches no one.
        assert order == ["add", "send"]

    async def test_a_post_stops_when_its_own_check_retires_the_run(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        pending = store.create_occurrence(event.event_id, START)
        # Seeded from the previous run: 11 has left, and 12 is waiting for the
        # seat they hold.
        store.add_signup(
            occurrence_id=pending.occurrence_id,
            discord_user_id=11,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=pending.occurrence_id,
            discord_user_id=12,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )
        bot.guild = FakeGuild({12: "User 12"})
        # The post goes out and its message is deleted while the lookups are
        # in flight, so taking 11 off refreshes a message that is gone: the
        # NotFound retires this run and seeds tomorrow's.
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())

        await post_pending_occurrence(bot, event, pending, BEFORE_START)

        settled = store.get_occurrence(pending.occurrence_id)
        assert settled is not None
        assert settled.status is EventStatus.OVER
        # This run has been replaced, so its thread is not somewhere to
        # subscribe a roster or mention anybody.
        assert channel.thread.add_user.await_count == 0
        assert channel.thread.send.await_count == 0

    async def test_a_repost_stops_when_its_own_check_retires_the_run(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        occurrence = store.create_occurrence(event.event_id, START)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        store.add_signup(
            occurrence_id=posted.occurrence_id,
            discord_user_id=11,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=posted.occurrence_id,
            discord_user_id=12,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )
        bot.guild = FakeGuild({12: "User 12"})
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        # The move lands, and its replacement message is deleted while the
        # lookups are in flight: taking 11 off refreshes a message that is
        # gone, and the NotFound retires this run and seeds tomorrow's.
        new_channel.partial_message.edit = AsyncMock(
            side_effect=not_found_error()
        )

        reposted = await repost_occurrence(bot, moved, posted)

        settled = store.get_occurrence(posted.occurrence_id)
        assert settled is not None
        assert settled.status is EventStatus.OVER
        # There is no live post in the new channel, so the caller is told the
        # move moved nothing rather than counting it as refreshed - and the
        # replaced run's thread is not somewhere to subscribe or mention.
        assert reposted is None
        assert new_channel.thread.add_user.await_count == 0
        assert new_channel.thread.send.await_count == 0

    async def test_a_move_stands_when_the_roster_read_behind_it_fails(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        store.add_signup(
            occurrence_id=posted.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        bot.guild = FakeGuild({11: "User 11"})
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        real_get_occurrence = store.get_occurrence
        calls = {"count": 0}

        def refuse_the_verification(occurrence_id: int) -> Any:
            # Everything up to and including the move is done; the read that
            # confirms it is what fails.
            calls["count"] += 1
            if calls["count"] > 2:
                raise SQLAlchemyError("boom")
            return real_get_occurrence(occurrence_id)

        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_the_verification
        )

        reposted = await repost_occurrence(bot, moved, posted)

        # The new post is live and the old message is gone, so reporting the
        # move as failed would put the event's channel back and tell the
        # commander it stayed put, with its only post in the new channel.
        assert reposted is not None
        assert len(new_channel.sent) == 1
        old_channel.partial_message.delete.assert_awaited_once()

    async def test_a_move_announces_what_it_carried_when_the_read_fails(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        store.add_signup(
            occurrence_id=posted.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        bot.guild = FakeGuild({11: "User 11"})
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        real_get_occurrence = store.get_occurrence
        calls = {"count": 0}

        def refuse_the_verification(occurrence_id: int) -> Any:
            calls["count"] += 1
            if calls["count"] > 2:
                raise SQLAlchemyError("boom")
            return real_get_occurrence(occurrence_id)

        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_the_verification
        )
        # A category change's re-seat, handed over because the move deletes
        # the thread it would have been announced in.
        deferred = RosterUpdate(
            reassigned=(RoleChange(11, EventRole.DPS, EventRole.ALACRITY_DPS),)
        )

        reposted = await repost_occurrence(bot, moved, posted, deferred)

        # The move is reported as done, so nothing after this would have said
        # what it carried - and the row already names the thread it opened.
        assert reposted is not None
        assert new_channel.thread.send.await_count == 1
        assert new_channel.thread.send.await_args is not None
        assert "<@11>" in new_channel.thread.send.await_args.args[0]

    async def test_a_removal_answers_when_the_run_reread_is_refused(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 13, 14, 15, 16)}
        )
        real_get_event = store.get_event
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            nonlocal refusing
            refusing = True
            return real_set_auto_signup(*args, **kwargs)

        def refuse_once_armed(event_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_event(event_id)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_event = refuse_once_armed  # type: ignore[method-assign]
        channel.thread.send.reset_mock()

        # Answered as its own outcome, not as the None that means "not on
        # the roster": both callers read that None as absence and would tell
        # somebody they were never signed up while their signup is there.
        with pytest.raises(RosterUnreadable):
            await remove_signup(bot, event, occurrence, 12)

        assert store.get_signup(occurrence.occurrence_id, 12) is not None
        # 11 had left and 16 has their seat: committed, and announced before
        # the raise because the removal this was folding into never happened.
        promoted = store.get_signup(occurrence.occurrence_id, 16)
        assert promoted is not None
        assert not promoted.waitlisted
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    async def test_a_post_announces_the_check_when_the_reread_is_refused(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        pending = store.create_occurrence(event.event_id, START)
        store.add_signup(
            occurrence_id=pending.occurrence_id,
            discord_user_id=11,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=pending.occurrence_id,
            discord_user_id=12,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )
        # 11 has left, so the check frees the seat 12 is waiting for - and
        # the read that confirms the post afterwards is refused.
        guild = FakeGuild({12: "User 12"})
        real_get_occurrence = store.get_occurrence
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            nonlocal refusing
            refusing = True
            return real_set_auto_signup(*args, **kwargs)

        def refuse_once_armed(occurrence_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_occurrence(occurrence_id)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_once_armed
        )
        bot.guild = guild

        posted = await post_pending_occurrence(
            bot, event, pending, BEFORE_START
        )

        # The post stands, and what the check moved is said in the thread it
        # opened rather than lost with the read.
        assert posted is not None
        promoted = store.get_signup(pending.occurrence_id, 12)
        assert promoted is not None
        assert not promoted.waitlisted
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@12>" in channel.thread.send.await_args.args[0]

    async def test_a_repost_subscribes_the_roster_before_it_pings_them(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        store.add_signup(
            occurrence_id=posted.occurrence_id,
            discord_user_id=12,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        bot.guild = FakeGuild({12: "User 12"})
        order: list[str] = []

        async def record_add(_member: Any) -> None:
            order.append("add")

        async def record_send(_content: Any) -> None:
            order.append("send")

        new_channel.thread.add_user = AsyncMock(side_effect=record_add)
        new_channel.thread.send = AsyncMock(side_effect=record_send)

        await repost_occurrence(
            bot,
            moved,
            posted,
            RosterUpdate(
                reassigned=(
                    RoleChange(12, EventRole.DPS, EventRole.ALACRITY_DPS),
                )
            ),
        )

        # A mention only reaches a member who is in the thread to receive it,
        # and the move has just opened a thread nobody is in yet.
        assert order == ["add", "send"]

    async def test_a_prune_that_fails_partway_reports_what_it_did(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15, 16)}
        )
        real_remove = store.remove_signup
        removals = 0

        def fail_after_the_first(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            nonlocal removals
            removals += 1
            if removals > 1:
                raise SQLAlchemyError("boom")
            return real_remove(occurrence_id, discord_user_id)

        store.remove_signup = (  # type: ignore[method-assign]
            fail_after_the_first
        )

        departed, update = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        # The first removal and the promotion behind it are committed, so
        # reporting nothing would lose the promotion's announcement and let a
        # caller merge an update that still names the member who went.
        assert departed == [11]
        assert [signup.discord_user_id for signup in update.promoted] == [16]
        assert store.get_signup(occurrence.occurrence_id, 13) is not None

    async def test_a_guild_that_answers_404_does_not_empty_the_roster(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        # The bot has been removed from the server, or it is gone: every
        # member lookup answers 404, and every member looks equally missing.
        bot.guild = FakeGuild({}, fetch_error=unknown_guild_error())

        departed, _ = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        # Only "unknown member" proves somebody left. Reading this as five
        # departures would take the whole roster off in one pass.
        assert departed == []
        assert len(store.get_signups(occurrence.occurrence_id)) == 5

    async def test_a_recovered_removal_reports_a_promotion_that_landed(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15, 16)}
        )
        # The removal and the resettle behind it both land; the refresh that
        # follows is what fails, so re-running the resettle finds nothing
        # left to move and the promotion is only visible in the rows.
        channel.partial_message.edit = AsyncMock(
            side_effect=forbidden_error(50013)
        )
        store.set_occurrence_needs_refresh = (  # type: ignore[method-assign]
            MagicMock(side_effect=SQLAlchemyError("boom"))
        )

        departed, update = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        assert departed == [11]
        promoted = store.get_signup(occurrence.occurrence_id, 16)
        assert promoted is not None
        assert not promoted.waitlisted
        assert [signup.discord_user_id for signup in update.promoted] == [16]

    async def test_a_signup_is_seated_against_a_category_saved_mid_check(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        guild = FakeGuild(
            {
                user_id: f"User {user_id}"
                for user_id in (11, 12, 13, 14, 15, 16)
            }
        )
        real_fetch = guild.fetch_member

        async def widen_the_event(user_id: int) -> Any:
            # A commander saves a category change while the lookups are in
            # flight: a raid seats ten where the fractal seated five.
            store.update_event(
                event_id=event.event_id,
                category=EventCategory.RAID,
                title=event.title,
                description=event.description,
                channel_id=event.channel_id,
                leader_discord_id=event.leader_discord_id,
                start_time=event.start_time,
                duration_minutes=event.duration_minutes,
                repeat_frequency=event.repeat_frequency,
                repeat_days=event.repeat_days,
            )
            return await real_fetch(user_id)

        guild.fetch_member = widen_the_event  # type: ignore[method-assign]
        bot.guild = guild

        signup = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )

        # Seating against the capacity the event had before the save would
        # send them to the waitlist over a squad shape that no longer exists.
        assert not signup.waitlisted

    async def test_a_snapshot_read_that_fails_keeps_the_removals_made(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        # 11 and 13 have both left; the store starts refusing reads between
        # the two removals.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15, 16)}
        )
        real_get_signups = store.get_signups
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            # Disabling the automatic sign-up is the last thing the prune
            # does with a member it removed, so this arms the failure exactly
            # between the first removal and the read that opens the second.
            nonlocal refusing
            refusing = True
            return real_set_auto_signup(*args, **kwargs)

        def refuse_once_armed(occurrence_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_signups(occurrence_id)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_signups = refuse_once_armed  # type: ignore[method-assign]

        departed, update = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        # 11 is off the roster and 16 holds the seat that freed, both
        # committed before the read for 13 failed. Letting that failure carry
        # the whole check away would lose the promotion's announcement and
        # report a roster that no longer exists.
        assert departed == [11]
        assert [signup.discord_user_id for signup in update.promoted] == [16]
        assert store.get_signup(occurrence.occurrence_id, 13) is not None

    async def test_a_waitlist_confirmation_announces_the_check(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        # 14 has left, so the check hands their seat to the member waiting
        # for one - while the edit behind it only gets as far as offering its
        # author the waitlist.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 13, 15, 16)}
        )
        channel.thread.send.reset_mock()

        offered = await apply_signup_edit(
            bot, event, occurrence, 13, EventRole.QUICKNESS_HEAL, ()
        )

        assert offered.needs_waitlist_confirmation
        promoted = store.get_signup(occurrence.occurrence_id, 16)
        assert promoted is not None
        assert not promoted.waitlisted
        # That promotion is committed whatever the member answers, and a
        # confirmed edit re-checks a roster that is settled by then, so this
        # is the only chance to say it happened.
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    async def test_an_edit_refused_by_the_limit_announces_the_check(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        store.set_signup_edit_tokens(
            occurrence.occurrence_id,
            13,
            0.0,
            datetime.now(UTC),
        )
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 13, 15, 16)}
        )
        channel.thread.send.reset_mock()

        with pytest.raises(ValueError):
            await apply_signup_edit(
                bot, event, occurrence, 13, EventRole.ALACRITY_DPS, ()
            )

        # The edit is refused, but the check ahead of it already moved the
        # roster: an editor out of tokens must not cost the thread that.
        promoted = store.get_signup(occurrence.occurrence_id, 16)
        assert promoted is not None
        assert not promoted.waitlisted
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    async def test_a_seating_refused_without_a_role_announces_the_check(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 13, 15, 16)}
        )
        channel.thread.send.reset_mock()

        with pytest.raises(ValueError):
            await seat_signup(bot, event, occurrence, 17, None, ())

        # A call that raises hands its caller no update to fold, so the
        # movement the check made is announced here or nowhere.
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    def category_changer(
        self,
        store: EventStore,
        event: Any,
        guild: Any,
        category: EventCategory,
    ) -> Any:
        """Save the event under another category from inside a lookup."""
        real_fetch = guild.fetch_member

        async def change_the_category(user_id: int) -> Any:
            store.update_event(
                event_id=event.event_id,
                category=category,
                title=event.title,
                description=event.description,
                channel_id=event.channel_id,
                leader_discord_id=event.leader_discord_id,
                start_time=event.start_time,
                duration_minutes=event.duration_minutes,
                repeat_frequency=event.repeat_frequency,
                repeat_days=event.repeat_days,
            )
            return await real_fetch(user_id)

        return change_the_category

    async def test_a_signup_drops_a_role_a_headcount_event_cannot_hold(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.DPS, ()
        )
        guild = FakeGuild({11: "User 11", 12: "User 12"})
        changer = self.category_changer(
            store,
            event,
            guild,
            EventCategory.WVW,
        )
        guild.fetch_member = changer  # type: ignore[method-assign]
        bot.guild = guild

        signup, _ = await seat_signup(
            bot, event, occurrence, 12, EventRole.QUICKNESS_HEAL, ()
        )

        # A headcount event has no role to hold, so storing the one picked
        # against the old category would leave it waiting to come back to
        # life the next time somebody makes this a raid.
        assert signup.role is None
        assert signup.assigned_role is None
        assert not signup.waitlisted

    async def test_a_signup_normalizes_a_role_the_new_category_dropped(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.DPS, ()
        )
        guild = FakeGuild({11: "User 11", 12: "User 12"})
        changer = self.category_changer(
            store,
            event,
            guild,
            EventCategory.DUNGEON,
        )
        guild.fetch_member = changer  # type: ignore[method-assign]
        bot.guild = guild

        signup, _ = await seat_signup(
            bot, event, occurrence, 12, EventRole.QUICKNESS_HEAL, ()
        )

        # A dungeon has no quickness healer to seat, and solving for one
        # would waitlist this member over a DPS seat standing open.
        assert signup.role is EventRole.DPS
        assert signup.assigned_role is EventRole.DPS
        assert not signup.waitlisted

    async def test_an_edit_normalizes_a_role_the_new_category_dropped(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.DPS, ()
        )
        guild = FakeGuild({11: "User 11"})
        changer = self.category_changer(
            store,
            event,
            guild,
            EventCategory.DUNGEON,
        )
        guild.fetch_member = changer  # type: ignore[method-assign]
        bot.guild = guild

        result = await apply_signup_edit(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )

        # A dungeon is still role-based, so the guard above lets this
        # through; it seats no healer, so judging the selection as it stands
        # would offer the waitlist over a DPS seat standing open and then
        # store a role the category cannot assign.
        assert not result.needs_waitlist_confirmation
        assert result.signup is not None
        assert result.signup.role is EventRole.DPS
        assert result.signup.assigned_role is EventRole.DPS
        assert not result.signup.waitlisted

    async def test_an_edit_hands_back_the_token_it_could_not_use(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        original = await complete_signup(
            bot, event, occurrence, 11, EventRole.DPS, ()
        )

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise SQLAlchemyError("boom")

        # The token is spent before this write, and each store call commits
        # on its own, so the spend outlives the edit that failed.
        store.update_signup_roles = refuse  # type: ignore[method-assign]

        with pytest.raises(ValueError, match="could not be updated"):
            await apply_signup_edit(
                bot, event, occurrence, 11, EventRole.QUICKNESS_DPS, ()
            )

        # Three edits is the whole allowance, so one bought by an edit that
        # never landed is worth handing back before telling them to retry.
        refunded = store.get_signup(occurrence.occurrence_id, 11)
        assert refunded is not None
        assert refunded.role is EventRole.DPS
        assert refunded.edit_tokens == original.edit_tokens

    async def test_an_edit_whose_reseat_fails_still_stands(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.DPS, ()
        )
        # Nobody has left, so the check moves nothing and the only failure
        # is the re-seat behind the edit itself.
        bot.guild = FakeGuild({11: "User 11"})

        def refuse(occurrence_id: int, assignments: Any) -> None:
            raise SQLAlchemyError("boom")

        store.apply_roster_assignments = refuse  # type: ignore[method-assign]

        result = await apply_signup_edit(
            bot, event, occurrence, 11, EventRole.QUICKNESS_DPS, ()
        )

        # The declaration is committed by the time the re-seat runs, so
        # reporting a failed edit would send the member back to spend
        # another token on a change that is already theirs.
        assert result.signup is not None
        assert result.signup.role is EventRole.QUICKNESS_DPS
        stored = store.get_signup(occurrence.occurrence_id, 11)
        assert stored is not None
        assert stored.role is EventRole.QUICKNESS_DPS
        assert not stored.waitlisted
        channel.partial_message.edit.assert_awaited()

    async def test_an_edit_the_store_refuses_announces_the_check(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        # 14 has left, so the check frees their DPS seat and 16 moves up.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 13, 15, 16)}
        )

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise SQLAlchemyError("boom")

        # Only this edit spends a token, so nothing before it is refused.
        store.set_signup_edit_tokens = refuse  # type: ignore[method-assign]
        channel.thread.send.reset_mock()

        with pytest.raises(ValueError, match="could not be updated"):
            await apply_signup_edit(
                bot,
                event,
                occurrence,
                13,
                EventRole.DPS,
                (EventRole.QUICKNESS_DPS,),
            )

        # The edit flow answers a ValueError and nothing else, so the
        # refusal has to arrive as one - and the promotion the check
        # committed is announced rather than escaping with it.
        edited = store.get_signup(occurrence.occurrence_id, 13)
        assert edited is not None
        assert edited.flex_roles == ()
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    async def test_a_removal_says_so_when_it_cannot_read_the_seat(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        # 13 left the server, so the check takes them off - and the read
        # that would have said what it took off is refused.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 14, 15)}
        )
        real_get_signup = store.get_signup
        refusing = True

        def refuse_the_first_read(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            nonlocal refusing
            if refusing and discord_user_id == 13:
                refusing = False
                raise SQLAlchemyError("boom")
            return real_get_signup(occurrence_id, discord_user_id)

        store.get_signup = refuse_the_first_read  # type: ignore[method-assign]

        with pytest.raises(RosterUnreadable):
            await remove_signup(bot, event, occurrence, 13)

        # They are off the roster, so answering "not signed up" would deny
        # the removal the check made; the store not saying is what happened.
        assert real_get_signup(occurrence.occurrence_id, 13) is None

    async def test_a_check_with_unknown_answers_is_asked_again(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        # 13's lookup is refused, which proves nothing about them; everyone
        # else answers definitely.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 14, 15)},
            fetch_error=forbidden_error(50001),
        )

        first, _ = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        assert first == []
        assert store.get_signup(occurrence.occurrence_id, 13) is not None
        # Discord answers this time, and 13 really has left.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 14, 15)}
        )

        second, _ = await check_roster_membership(bot, event, occurrence)

        # The window stands an answer down for a minute, and no answer was
        # established about the seat 13 is holding - so the next roster
        # change asks again rather than seating around them.
        assert second == [13]

    async def test_a_check_that_stops_partway_is_asked_again(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        # 11 and 13 have both left; the store refuses the read that opens
        # the second removal, so the sweep stops with one of them still on.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15)}
        )
        real_get_occurrence = store.get_occurrence
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            nonlocal refusing
            refusing = True
            return real_set_auto_signup(*args, **kwargs)

        def refuse_once_armed(occurrence_id: int) -> Any:
            nonlocal refusing
            if refusing:
                refusing = False
                raise SQLAlchemyError("boom")
            return real_get_occurrence(occurrence_id)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_once_armed
        )

        first, _ = await check_roster_membership(
            bot, event, occurrence, force=True
        )
        assert first == [11]
        assert store.get_signup(occurrence.occurrence_id, 13) is not None

        # The answer only stands for a minute when the roster is actually
        # clean: a sign-up moments later must not be seated around a seat
        # the sweep never freed.
        second, _ = await check_roster_membership(bot, event, occurrence)

        assert second == [13]
        assert store.get_signup(occurrence.occurrence_id, 13) is None

    async def test_a_removal_reports_a_member_its_own_check_took_off(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        # 13 left the server after the batch that picked them was drawn, so
        # this removal's own check is what takes them off.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 14, 15)}
        )

        removed, _ = await remove_signup(bot, event, occurrence, 13)

        # The commander asked for them off and they are off. Answering with
        # no row reads as "they were not signed up", which denies the
        # removal this call's own check had just made.
        assert removed is not None
        assert removed.discord_user_id == 13
        assert store.get_signup(occurrence.occurrence_id, 13) is None

    async def test_a_removal_still_reports_a_member_who_was_never_on(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 13, 14, 15)}
        )

        removed, _ = await remove_signup(bot, event, occurrence, 99)

        assert removed is None

    async def test_a_quiet_removal_announces_its_own_check_when_it_stops(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        # 14 has left, so this removal's own check frees their seat and
        # moves 16 up before the read that refuses.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 13, 15, 16)}
        )
        real_get_occurrence = store.get_occurrence
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            # The one departure is dealt with by the time its automatic
            # sign-up is switched off, so the next run read is this
            # removal's own.
            nonlocal refusing
            refusing = True
            return real_set_auto_signup(*args, **kwargs)

        def refuse_once_armed(occurrence_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_occurrence(occurrence_id)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_once_armed
        )
        channel.thread.send.reset_mock()

        with pytest.raises(RosterUnreadable):
            await remove_signup(
                bot,
                event,
                occurrence,
                13,
                notify=False,
            )

        # notify=False hands the announcement to the caller, but a call that
        # raises hands it nothing - and a commander's batch outlasting the
        # freshness window makes a check of its own right here, so the
        # promotion it committed is announced here or nowhere.
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    async def test_a_removal_the_store_refuses_announces_the_check(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        # 14 has left, so the check frees their DPS seat and 16 moves up;
        # the store then refuses the removal the commander asked for.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 13, 15, 16)}
        )
        real_remove = store.remove_signup

        def refuse_the_pick(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            if discord_user_id == 13:
                raise SQLAlchemyError("boom")
            return real_remove(occurrence_id, discord_user_id)

        store.remove_signup = refuse_the_pick  # type: ignore[method-assign]
        channel.thread.send.reset_mock()

        with pytest.raises(RosterUnreadable):
            await remove_signup(bot, event, occurrence, 13)

        # A sign-out and a commander's batch both handle RosterUnreadable,
        # so the refusal answers them instead of escaping; nothing of this
        # removal is committed, and the check's promotion is announced.
        assert store.get_signup(occurrence.occurrence_id, 13) is not None
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    async def test_a_removal_whose_resettle_fails_still_stands(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        # Nobody has left, so the only failure is the re-seat behind the
        # removal the commander asked for.
        bot.guild = FakeGuild(
            {
                user_id: f"User {user_id}"
                for user_id in (11, 12, 13, 14, 15, 16)
            }
        )

        def refuse(occurrence_id: int, assignments: Any) -> None:
            raise SQLAlchemyError("boom")

        store.apply_roster_assignments = refuse  # type: ignore[method-assign]
        channel.thread.remove_user.reset_mock()

        removed, _ = await remove_signup(bot, event, occurrence, 13)

        # The row is gone by the time the re-seat runs, so reporting this as
        # a removal that did not happen would leave the member in the thread
        # and send them to a retry with no signup left to remove.
        assert removed is not None
        assert store.get_signup(occurrence.occurrence_id, 13) is None
        channel.thread.remove_user.assert_awaited_once()
        # The seat it freed is left for the next roster change to fill.
        still_waiting = store.get_signup(occurrence.occurrence_id, 16)
        assert still_waiting is not None
        assert still_waiting.waitlisted

    async def test_an_edit_stands_when_its_read_back_is_refused(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        original = await complete_signup(
            bot, event, occurrence, 11, EventRole.DPS, ()
        )
        real_get_signup = store.get_signup
        real_apply = store.apply_roster_assignments
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            # The resettle is the last write the edit makes, so the read
            # that refuses is the one that reads the row back.
            nonlocal refusing
            result = real_apply(*args, **kwargs)
            refusing = True
            return result

        def refuse_once_armed(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_signup(occurrence_id, discord_user_id)

        store.apply_roster_assignments = (  # type: ignore[method-assign]
            arm_the_refusal
        )
        store.get_signup = refuse_once_armed  # type: ignore[method-assign]

        result = await apply_signup_edit(
            bot, event, occurrence, 11, EventRole.QUICKNESS_DPS, ()
        )

        # The declaration is committed by then, so refusing the edit would
        # spend a second token on a change already on the roster and lose
        # the announcement and the message refresh with it.
        assert result.signup is not None
        assert result.signup.role is EventRole.QUICKNESS_DPS
        # Described from the write and corrected by what the resettle moved,
        # which is where the assigned role comes from.
        assert result.signup.assigned_role is EventRole.QUICKNESS_DPS
        stored = real_get_signup(occurrence.occurrence_id, 11)
        assert stored is not None
        assert stored.role is EventRole.QUICKNESS_DPS
        assert stored.edit_tokens < original.edit_tokens
        assert stored.edit_tokens > original.edit_tokens - 2.0
        channel.partial_message.edit.assert_awaited()

    async def test_an_edit_reports_an_automatic_signup_it_could_not_update(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(bot, event, occurrence, 11, EventRole.DPS, ())
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise SQLAlchemyError("boom")

        store.set_auto_signup = refuse  # type: ignore[method-assign]

        result = await apply_signup_edit(
            bot, event, occurrence, 11, EventRole.QUICKNESS_DPS, ()
        )

        # The edit itself applied, so it is not refused; the snapshot that
        # seeds next week's roster still holds the old roles, and nothing
        # retries it, so that has to reach the member.
        assert result.signup is not None
        assert result.signup.role is EventRole.QUICKNESS_DPS
        assert result.auto_signup_stale

    async def test_a_seating_the_store_refuses_announces_the_check(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        # 14 has left, so the check frees their seat and moves 16 up into
        # it; the store then refuses the newcomer's own row.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 13, 15, 16)}
        )
        real_add_signup = store.add_signup

        def refuse_the_newcomer(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("discord_user_id") == 17:
                raise SQLAlchemyError("boom")
            return real_add_signup(*args, **kwargs)

        store.add_signup = refuse_the_newcomer  # type: ignore[method-assign]
        channel.thread.send.reset_mock()

        with pytest.raises(ValueError, match="could not be updated"):
            await seat_signup(bot, event, occurrence, 17, EventRole.DPS, ())

        # The member is on a deferred interaction that only answers a
        # ValueError, and the promotion the check made is committed, so it
        # is announced here rather than escaping with the write.
        assert store.get_signup(occurrence.occurrence_id, 17) is None
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    async def test_a_reseat_the_store_refuses_announces_the_check(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A fractal seats one quickness in total, so 12 sits on their
        # alacrity flex while 11 holds it.
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_DPS, ()
        )
        await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_HEAL,
            (EventRole.ALACRITY_HEAL,),
        )
        # 11 has left, so the check takes their seat back and 12 moves to
        # the quickness role they asked for in the first place.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 17)}
        )
        real_apply = store.apply_roster_assignments
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            # The one departure is dealt with by the time its automatic
            # sign-up is switched off, so the next re-seat is the seating's.
            nonlocal refusing
            refusing = True
            return real_set_auto_signup(*args, **kwargs)

        def refuse_once_armed(*args: Any, **kwargs: Any) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_apply(*args, **kwargs)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.apply_roster_assignments = (  # type: ignore[method-assign]
            refuse_once_armed
        )
        channel.thread.send.reset_mock()

        with pytest.raises(ValueError, match="could not be updated"):
            await seat_signup(bot, event, occurrence, 17, EventRole.DPS, ())

        assert store.get_signup(occurrence.occurrence_id, 17) is None
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@12>" in channel.thread.send.await_args.args[0]

    async def test_an_edit_refuses_a_category_change_made_mid_check(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        # 11 has left, so the check frees the healer seat and 16 moves up.
        guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 13, 14, 15, 16)}
        )
        real_fetch = guild.fetch_member

        async def change_the_category(user_id: int) -> Any:
            # A commander saves the event as a headcount category while the
            # lookups are in flight.
            store.update_event(
                event_id=event.event_id,
                category=EventCategory.WVW,
                title=event.title,
                description=event.description,
                channel_id=event.channel_id,
                leader_discord_id=event.leader_discord_id,
                start_time=event.start_time,
                duration_minutes=event.duration_minutes,
                repeat_frequency=event.repeat_frequency,
                repeat_days=event.repeat_days,
            )
            return await real_fetch(user_id)

        guild.fetch_member = change_the_category  # type: ignore[method-assign]
        bot.guild = guild
        channel.thread.send.reset_mock()

        with pytest.raises(ValueError, match="no roles to edit"):
            await apply_signup_edit(
                bot,
                event,
                occurrence,
                13,
                EventRole.QUICKNESS_HEAL,
                (),
            )

        # The event has no roles to hold this choice, so it is refused
        # rather than written and left waiting for a category change back.
        edited = store.get_signup(occurrence.occurrence_id, 13)
        assert edited is not None
        assert edited.role is EventRole.DPS
        # The check's own movement is committed, and this exit is the last
        # chance to say so.
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    async def test_an_occurrence_read_that_fails_keeps_the_removals_made(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        # 11 and 13 have both left; the store starts refusing the read that
        # opens an iteration between the two removals.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15, 16)}
        )
        real_get_occurrence = store.get_occurrence
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            nonlocal refusing
            refusing = True
            return real_set_auto_signup(*args, **kwargs)

        def refuse_once_armed(occurrence_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_occurrence(occurrence_id)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_once_armed
        )

        departed, update = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        # Same rule as the roster read beside it: the removal of 11 and the
        # promotion behind it are committed, so a failure reading for 13 stops
        # the loop rather than carrying the whole check away.
        assert departed == [11]
        assert [signup.discord_user_id for signup in update.promoted] == [16]
        assert store.get_signup(occurrence.occurrence_id, 13) is not None

    async def test_a_prune_resettles_against_a_category_saved_mid_check(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        for user_id in (16, 17):
            waiting = await complete_signup(
                bot, event, occurrence, user_id, EventRole.DPS, ()
            )
            assert waiting.waitlisted
        guild = FakeGuild(
            {
                user_id: f"User {user_id}"
                for user_id in (11, 12, 14, 15, 16, 17)
            }
        )
        real_fetch = guild.fetch_member

        async def widen_the_event(user_id: int) -> Any:
            # A commander saves a category change while the lookups are in
            # flight: a raid seats ten where the fractal seated five.
            store.update_event(
                event_id=event.event_id,
                category=EventCategory.RAID,
                title=event.title,
                description=event.description,
                channel_id=event.channel_id,
                leader_discord_id=event.leader_discord_id,
                start_time=event.start_time,
                duration_minutes=event.duration_minutes,
                repeat_frequency=event.repeat_frequency,
                repeat_days=event.repeat_days,
            )
            return await real_fetch(user_id)

        guild.fetch_member = widen_the_event  # type: ignore[method-assign]
        bot.guild = guild

        departed, update = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        # 13 leaves one seat behind, but the squad is a raid now: both of the
        # members waiting for one get in. Re-seating against the capacity the
        # event had when the lookups started would seat only the first.
        assert departed == [13]
        promoted = sorted(
            signup.discord_user_id for signup in update.promoted
        )
        assert promoted == [16, 17]

    async def test_a_prune_stops_when_a_removal_retires_the_run(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        # 11 and 13 have both left, and the post was deleted by hand: taking
        # 11 off refreshes a message that answers NotFound, which retires the
        # run and seeds its successor - mid-loop.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15)}
        )
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())

        departed, _ = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        retired = store.get_occurrence(occurrence.occurrence_id)
        assert retired is not None
        assert retired.status is EventStatus.OVER
        # The run is over before its time, and no removal lands on it: 13
        # keeps their row rather than being taken off a roster that is
        # history, with the promotion behind it. The prune's own guard reads
        # the stored status for this; remove_signup refuses the same removal
        # a level down, so this holds either way and is pinned here.
        assert departed == [11]
        assert store.get_signup(occurrence.occurrence_id, 13) is not None

    async def test_a_removal_reseats_against_a_category_saved_mid_check(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        for user_id in (16, 17):
            waiting = await complete_signup(
                bot, event, occurrence, user_id, EventRole.DPS, ()
            )
            assert waiting.waitlisted
        # Nobody has left; what moves the roster here is the sign-out and the
        # save that lands while its check is asking.
        guild = FakeGuild(
            {
                user_id: f"User {user_id}"
                for user_id in (11, 12, 13, 14, 15, 16, 17)
            }
        )
        real_fetch = guild.fetch_member

        async def widen_the_event(user_id: int) -> Any:
            store.update_event(
                event_id=event.event_id,
                category=EventCategory.RAID,
                title=event.title,
                description=event.description,
                channel_id=event.channel_id,
                leader_discord_id=event.leader_discord_id,
                start_time=event.start_time,
                duration_minutes=event.duration_minutes,
                repeat_frequency=event.repeat_frequency,
                repeat_days=event.repeat_days,
            )
            return await real_fetch(user_id)

        guild.fetch_member = widen_the_event  # type: ignore[method-assign]
        bot.guild = guild

        _, update = await remove_signup(bot, event, occurrence, 15)

        # The squad is a raid by the time the seat is freed, so both members
        # waiting for one get in. Re-seating against the capacity the event
        # had when the lookups started would seat only the first.
        promoted = sorted(
            signup.discord_user_id for signup in update.promoted
        )
        assert promoted == [16, 17]

    async def test_a_check_announces_in_the_thread_a_move_just_opened(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 13, 14, 15, 16)}
        )
        real_fetch = guild.fetch_member
        moved = False

        async def move_the_occurrence(user_id: int) -> Any:
            # A channel move lands while the lookups are in flight: the old
            # thread is gone and the row names the one it opened.
            nonlocal moved
            if not moved:
                moved = True
                store.set_occurrence_message(
                    occurrence.occurrence_id,
                    new_channel.id,
                    556,
                    new_channel.thread.id,
                )
            return await real_fetch(user_id)

        guild.fetch_member = move_the_occurrence  # type: ignore[method-assign]
        bot.guild = guild

        departed, _ = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        # 11 has left, so 16 takes the healer seat - and hears about it where
        # the roster now is, not in a thread the move has deleted.
        assert departed == [11]
        assert new_channel.thread.send.await_count == 1
        assert new_channel.thread.send.await_args is not None
        assert "<@16>" in new_channel.thread.send.await_args.args[0]
        assert old_channel.thread.send.await_count == 0

    async def test_a_signup_answers_when_the_roster_reread_is_refused(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 13, 14, 15, 16)}
        )
        real_get_event = store.get_event
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            nonlocal refusing
            refusing = True
            return real_set_auto_signup(*args, **kwargs)

        def refuse_once_armed(event_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_event(event_id)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_event = refuse_once_armed  # type: ignore[method-assign]
        channel.thread.send.reset_mock()

        # The signup views answer a ValueError and nothing else, so a store
        # error escaping here leaves the member on "Signing you up...".
        with pytest.raises(ValueError, match="could not be read"):
            await complete_signup(
                bot, event, occurrence, 17, EventRole.DPS, ()
            )

        # 11 had left, and 16 has their seat: committed, and this is the last
        # chance to say so.
        promoted = store.get_signup(occurrence.occurrence_id, 16)
        assert promoted is not None
        assert not promoted.waitlisted
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@16>" in channel.thread.send.await_args.args[0]

    async def test_a_post_announces_when_the_roster_read_is_refused(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        pending = store.create_occurrence(event.event_id, START)
        store.add_signup(
            occurrence_id=pending.occurrence_id,
            discord_user_id=11,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=pending.occurrence_id,
            discord_user_id=12,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )
        bot.guild = FakeGuild({12: "User 12"})
        real_get_signups = store.get_signups
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            nonlocal refusing
            refusing = True
            return real_set_auto_signup(*args, **kwargs)

        def refuse_once_armed(occurrence_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_signups(occurrence_id)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_signups = refuse_once_armed  # type: ignore[method-assign]

        await post_pending_occurrence(bot, event, pending, BEFORE_START)

        # The read that failed is the one the subscriptions and the mention
        # were waiting on, so nobody is added to the thread - but 12 holds the
        # seat 11 left behind, and the line belongs in the thread whether or
        # not anyone is in it yet to see it arrive.
        promoted = store.get_signup(pending.occurrence_id, 12)
        assert promoted is not None
        assert not promoted.waitlisted
        assert channel.thread.add_user.await_count == 0
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@12>" in channel.thread.send.await_args.args[0]

    async def test_a_recovered_removal_disables_auto_signup_regardless(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 13, 14, 15, 16)}
        )
        # The deletion commits, and every re-seat after it is refused: the
        # first one inside remove_signup, and the recovery's retry.
        store.apply_roster_assignments = (  # type: ignore[method-assign]
            MagicMock(side_effect=SQLAlchemyError("boom"))
        )

        departed, _ = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        assert departed == [11]
        # The re-seat is beyond saving on this path, but switching the
        # automatic sign-up off is not, and it is the half that would
        # otherwise seed the member who left onto next week's run.
        auto = store.get_auto_signup(event.event_id, 11)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.NO

    async def test_a_post_stands_when_the_run_reread_is_refused(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        pending = store.create_occurrence(event.event_id, START)
        store.add_signup(
            occurrence_id=pending.occurrence_id,
            discord_user_id=11,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(),
            waitlisted=False,
        )
        guild = FakeGuild({11: "User 11"})
        real_fetch = guild.fetch_member
        real_get_occurrence = store.get_occurrence
        refusing = False

        async def arm_the_refusal(user_id: int) -> Any:
            # By the time the membership lookups run, the post is sent and
            # its id is stored; the reads that confirm it are what fail.
            nonlocal refusing
            refusing = True
            return await real_fetch(user_id)

        def refuse_once_armed(occurrence_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_occurrence(occurrence_id)

        guild.fetch_member = arm_the_refusal  # type: ignore[method-assign]
        bot.guild = guild
        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_once_armed
        )

        posted = await post_pending_occurrence(
            bot, event, pending, BEFORE_START
        )

        # Reporting this as a failed post would have the scheduler skip the
        # cleanup behind it - and for a run that is already over, never seed
        # the series' next one.
        assert posted is not None
        assert len(channel.sent) == 1

    async def test_a_recovered_removal_finishes_its_own_cleanup(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15, 16)}
        )
        real_apply = store.apply_roster_assignments
        refusals = 0

        def refuse_once(occurrence_id: int, assignments: Any) -> None:
            # The resettle behind the removal fails, then works: a store that
            # was refusing writes for a moment rather than for good.
            nonlocal refusals
            refusals += 1
            if refusals == 1:
                raise SQLAlchemyError("boom")
            return real_apply(occurrence_id, assignments)

        store.apply_roster_assignments = (  # type: ignore[method-assign]
            refuse_once
        )

        departed, update = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        # The removal itself completes whatever the re-seat behind it did,
        # so the prune goes on to 13 rather than stopping on a member who is
        # already off the roster.
        assert departed == [11, 13]
        # The seat 11 freed goes to the waitlist rather than sitting open for
        # the next sign-up to take ahead of it...
        promoted = store.get_signup(occurrence.occurrence_id, 16)
        assert promoted is not None
        assert not promoted.waitlisted
        assert [signup.discord_user_id for signup in update.promoted] == [16]
        # ...and their automatic sign-up is off, so the next occurrence does
        # not seed them again.
        entries = store.get_auto_signup_entries(event.event_id)
        assert [entry.discord_user_id for entry in entries] == []

    async def test_a_removal_that_fails_after_committing_is_reported(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15)}
        )

        def refuse(occurrence_id: int, assignments: Any) -> None:
            # The resettle behind a removal, which runs once the deletion has
            # already committed.
            raise SQLAlchemyError("boom")

        store.apply_roster_assignments = (  # type: ignore[method-assign]
            refuse
        )

        departed, _ = await check_roster_membership(
            bot, event, occurrence, force=True
        )

        # 11 is off the roster whatever the resettle did, so reporting no
        # departure would leave a caller merging an announcement that still
        # names the seat they held. 13 had left too, and a removal that
        # committed is not a reason to leave them on it.
        assert store.get_signup(occurrence.occurrence_id, 11) is None
        assert store.get_signup(occurrence.occurrence_id, 13) is None
        assert departed == [11, 13]

    async def test_a_signup_announces_the_check_and_its_seating_once(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A raid seats two quickness. The check promotes the waitlisted
        # quickness DPS into the seat a departure frees, and the sign-up
        # behind it takes the second quickness seat and flexes them again.
        event, occurrence = await post_new_event(
            bot, store, EventCategory.RAID
        )
        await complete_signup(bot, event, occurrence, 11, EventRole.DPS, ())
        await complete_signup(
            bot, event, occurrence, 12, EventRole.QUICKNESS_HEAL, ()
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=13,
            role=EventRole.QUICKNESS_DPS,
            assigned_role=None,
            flex_roles=(EventRole.DPS,),
            waitlisted=True,
        )
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 13, 14)}
        )
        channel.thread.send.reset_mock()

        await complete_signup(
            bot, event, occurrence, 14, EventRole.QUICKNESS_DPS, ()
        )

        promoted = store.get_signup(occurrence.occurrence_id, 13)
        assert promoted is not None
        assert not promoted.waitlisted
        # One interaction says one thing about each member: telling 13 they
        # moved up as a quickness DPS and then moved again would be the same
        # sign-up contradicting itself.
        assert channel.thread.send.await_count == 1

    async def test_a_sign_out_is_not_announced_as_a_promotion_first(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.QUICKNESS_HEAL, ()
        )
        assert waiting.waitlisted
        # 11 holds the healer seat 16 is waiting for, and has left.
        bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 13, 14, 15, 16)}
        )
        channel.thread.send.reset_mock()

        await remove_signup(bot, event, occurrence, 16)

        # The check promotes 16 into the seat 11 vacated and this removal
        # takes them straight back off it. Announcing the promotion on its own
        # would tell the thread two contradictory things about one member.
        assert store.get_signup(occurrence.occurrence_id, 16) is None
        assert channel.thread.send.await_count == 0

    async def test_a_repost_checks_again_after_the_editor_just_did(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        for user_id in (11, 12):
            store.add_signup(
                occurrence_id=posted.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        # /event edit checks this roster before drawing its preview, and finds
        # everyone present.
        bot.guild = FakeGuild({11: "User 11", 12: "User 12"})
        await check_roster_membership(bot, event, posted, force=True)
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        # 11 leaves while the channel picker and its confirmation sit open.
        bot.guild = FakeGuild({12: "User 12"})

        await repost_occurrence(bot, moved, posted)

        # Answering the move from the preview's check would carry them across
        # and subscribe them to the replacement thread.
        assert [
            signup.discord_user_id
            for signup in store.get_signups(posted.occurrence_id)
        ] == [12]
        assert new_channel.thread.add_user.await_count == 1

    async def test_a_sign_out_does_not_promote_into_a_run_that_just_ended(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        waiting = await complete_signup(
            bot, event, occurrence, 16, EventRole.DPS, ()
        )
        assert waiting.waitlisted
        self.end_the_run_mid_lookup(
            bot,
            store,
            event,
            occurrence,
            {
                user_id: f"User {user_id}"
                for user_id in (11, 12, 13, 14, 15, 16)
            },
        )

        removed, update = await remove_signup(bot, event, occurrence, 15)

        # The seat is freed and handed to the waitlist in one breath, so a run
        # that ended during the lookups must stop the whole removal - not just
        # the promotion behind it.
        assert removed is None
        assert update.promoted == ()
        assert store.get_signup(occurrence.occurrence_id, 15) is not None
        still_waiting = store.get_signup(occurrence.occurrence_id, 16)
        assert still_waiting is not None
        assert still_waiting.waitlisted

    async def test_a_signup_is_refused_when_the_check_retires_the_run(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # Somebody deleted the event post, so the refresh behind the check's
        # own removal answers NotFound - which retires the occurrence and
        # seeds the series' next run well before this one's time is up.
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        store.add_signup(
            occurrence_id=posted.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        channel.partial_message.edit = AsyncMock(
            side_effect=not_found_error()
        )
        bot.guild = FakeGuild({12: "User 12"})

        with pytest.raises(ValueError, match="already ended"):
            await complete_signup(
                bot, event, posted, 12, EventRole.QUICKNESS_HEAL, ()
            )

        # The run is retired and replaced, so its status says so even though
        # its start time has not passed. Recomputing from the schedule alone
        # would read it as open and seat this member onto a dead roster.
        retired = store.get_occurrence(posted.occurrence_id)
        assert retired is not None
        assert retired.status is EventStatus.OVER
        assert store.get_signup(posted.occurrence_id, 12) is None

    async def test_a_repost_does_not_retire_an_event_whose_message_is_gone(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        # Somebody deleted the old post by hand, so editing it answers
        # NotFound - the answer that retires an occurrence for good.
        old_channel.partial_message.edit = AsyncMock(
            side_effect=not_found_error()
        )
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        for user_id in (11, 12):
            store.add_signup(
                occurrence_id=posted.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        bot.guild = FakeGuild({12: "User 12"})

        await repost_occurrence(bot, moved, posted)

        # The check refreshes the post it is moving to, not the one being left
        # behind, so nothing answers NotFound: the run stays live and the
        # series is not handed a successor it does not want yet.
        assert [
            occurrence.occurrence_id
            for occurrence in store.get_event_occurrences(event.event_id)
        ] == [posted.occurrence_id]
        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.status is not EventStatus.OVER
        assert [
            signup.discord_user_id
            for signup in store.get_signups(posted.occurrence_id)
        ] == [12]

    async def test_several_departures_cost_one_round_of_lookups(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.fill_fractal(bot, store)
        guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (12, 14, 15, 16)}
        )
        bot.guild = guild

        await complete_signup(bot, event, occurrence, 16, EventRole.DPS, ())

        assert store.get_signup(occurrence.occurrence_id, 11) is None
        assert store.get_signup(occurrence.occurrence_id, 13) is None
        # Each removal goes through remove_signup, which asks for a check of
        # its own: the roster is looked up once for the whole prune rather
        # than again for every member it takes off.
        assert sorted(guild.fetched) == [11, 12, 13, 14, 15]

    async def test_a_roster_checked_moments_ago_is_not_checked_again(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (11, 12, 13)}
        )
        bot.guild = guild

        await complete_signup(
            bot, event, occurrence, 12, EventRole.ALACRITY_DPS, ()
        )
        first_round = list(guild.fetched)
        await complete_signup(bot, event, occurrence, 13, EventRole.DPS, ())

        # Every member on the roster is a fetch, so a burst of sign-ups on a
        # fifty-seat roster must not re-ask about all fifty per click.
        assert first_round == [11]
        assert guild.fetched == first_round

    async def test_a_commander_gets_an_answer_of_their_own(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        bot.guild = FakeGuild({11: "User 11", 12: "User 12"})
        # A sign-up checks the roster with both members present, and 11 leaves
        # a moment later.
        await complete_signup(
            bot, event, occurrence, 12, EventRole.ALACRITY_DPS, ()
        )
        memberships = {
            11: GuildMembership("Gone", False),
            12: GuildMembership("User 12", True),
        }

        unforced, _ = await check_roster_membership(
            bot,
            event,
            occurrence,
            memberships=memberships,
        )
        forced, _ = await check_roster_membership(
            bot,
            event,
            occurrence,
            memberships=memberships,
            force=True,
        )

        # The picker and /event edit are the commander asking about the roster
        # now, so they are answered fresh rather than from the check a
        # sign-up made seconds earlier.
        assert unforced == []
        assert forced == [11]

    async def test_a_roster_check_without_a_server_leaves_everyone_seated(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )

        await complete_signup(
            bot, event, occurrence, 12, EventRole.ALACRITY_DPS, ()
        )

        # Only the server can say who is still in it; guessing would cost
        # members their seats, so the roster stands.
        assert store.get_signup(occurrence.occurrence_id, 11) is not None
        # And nothing was asked of Discord either, because no lookup could
        # have answered the question.
        assert bot.users == {}

    async def test_a_check_that_cannot_be_made_still_seats_the_member(
        self,
        bot: Any,
        store: EventStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        bot.guild = FakeGuild({11: "User 11", 12: "User 12"})

        async def refuse(*args: Any, **kwargs: Any) -> Any:
            raise forbidden_error(50001)

        monkeypatch.setattr(posting_roster, "resolve_guild_memberships", refuse)

        signup = await complete_signup(
            bot, event, occurrence, 12, EventRole.ALACRITY_DPS, ()
        )

        # The sign-up is the member's; the check behind it is housekeeping.
        assert not signup.waitlisted
        assert store.get_signup(occurrence.occurrence_id, 11) is not None


class TestRemoveSignupResettle:
    async def test_flexed_member_snaps_back_to_primary_on_departure(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (),
        )
        flexed = await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_DPS,
            (EventRole.ALACRITY_HEAL,),
        )
        assert flexed.assigned_role is EventRole.ALACRITY_HEAL

        removed, update = await remove_signup(bot, event, occurrence, 11)

        assert removed is not None
        assert update.reassigned == (
            RoleChange(
                discord_user_id=12,
                old_role=EventRole.ALACRITY_HEAL,
                new_role=EventRole.QUICKNESS_DPS,
            ),
        )
        stored = store.get_signup(occurrence.occurrence_id, 12)
        assert stored is not None
        assert stored.assigned_role is EventRole.QUICKNESS_DPS
        channel.thread.send.assert_awaited_once()
        send = channel.thread.send.await_args
        assert send is not None
        assert "<@12>" in send.args[0]

    async def test_promotion_can_reshuffle_seated_flexers(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        for user_id, role, flex_roles in (
            (11, EventRole.ALACRITY_HEAL, ()),
            (12, EventRole.QUICKNESS_DPS, (EventRole.DPS,)),
            (13, EventRole.DPS, ()),
            (14, EventRole.DPS, ()),
        ):
            await complete_signup(
                bot,
                event,
                occurrence,
                user_id,
                role,
                flex_roles,
            )
        waiting = await complete_signup(
            bot,
            event,
            occurrence,
            15,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        assert waiting.waitlisted

        removed, update = await remove_signup(bot, event, occurrence, 11)

        # The rigid Quickness Heal only fits once the seated quickness flexer
        # moves to plain DPS; one departure produces both a promotion and a
        # reassignment, announced together.
        assert removed is not None
        assert [
            signup.discord_user_id for signup in update.promoted
        ] == [15]
        assert update.promoted[0].assigned_role is EventRole.QUICKNESS_HEAL
        assert update.reassigned == (
            RoleChange(
                discord_user_id=12,
                old_role=EventRole.QUICKNESS_DPS,
                new_role=EventRole.DPS,
            ),
        )
        channel.thread.send.assert_awaited_once()
        send = channel.thread.send.await_args
        assert send is not None
        assert "<@15>" in send.args[0]
        assert "<@12>" in send.args[0]

    async def test_single_departure_promotes_multiple_waitlisted(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        for user_id, role, flex_roles in (
            (11, EventRole.QUICKNESS_HEAL, ()),
            (12, EventRole.ALACRITY_DPS, (EventRole.DPS,)),
            (13, EventRole.DPS, ()),
            (14, EventRole.DPS, ()),
        ):
            await complete_signup(
                bot,
                event,
                occurrence,
                user_id,
                role,
                flex_roles,
            )
        first_waiting = await complete_signup(
            bot,
            event,
            occurrence,
            15,
            EventRole.QUICKNESS_DPS,
            (),
        )
        second_waiting = await complete_signup(
            bot,
            event,
            occurrence,
            16,
            EventRole.ALACRITY_HEAL,
            (),
        )
        assert first_waiting.waitlisted
        assert second_waiting.waitlisted

        removed, update = await remove_signup(bot, event, occurrence, 11)

        assert removed is not None
        assert [
            signup.discord_user_id for signup in update.promoted
        ] == [15, 16]
        signups = store.get_signups(occurrence.occurrence_id)
        assert not any(signup.waitlisted for signup in signups)
        assert is_roster_full(event.capacity, signups)
        seats = {
            signup.discord_user_id: signup.assigned_role
            for signup in signups
        }
        assert seats == {
            12: EventRole.DPS,
            13: EventRole.DPS,
            14: EventRole.DPS,
            15: EventRole.QUICKNESS_DPS,
            16: EventRole.ALACRITY_HEAL,
        }

    async def test_removing_waitlisted_member_leaves_roster_untouched(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        waiting = await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        assert waiting.waitlisted

        removed, update = await remove_signup(bot, event, occurrence, 12)

        assert removed is not None
        assert not update.has_changes
        stored = store.get_signup(occurrence.occurrence_id, 11)
        assert stored is not None
        assert stored.assigned_role is EventRole.QUICKNESS_HEAL
        channel.thread.send.assert_not_awaited()

    async def test_ping_failure_does_not_fail_the_removal(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        channel.thread.send = AsyncMock(side_effect=forbidden_error(50001))
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (),
        )
        await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_DPS,
            (EventRole.ALACRITY_HEAL,),
        )

        removed, update = await remove_signup(bot, event, occurrence, 11)

        assert removed is not None
        assert len(update.reassigned) == 1
        stored = store.get_signup(occurrence.occurrence_id, 12)
        assert stored is not None
        assert stored.assigned_role is EventRole.QUICKNESS_DPS


class TestApplySignupEdit:
    async def test_seated_edit_keeps_seat_and_signup_time(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        original = await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (),
        )

        result = await apply_signup_edit(
            bot,
            event,
            occurrence,
            11,
            EventRole.ALACRITY_DPS,
            (EventRole.DPS,),
        )

        assert not result.needs_waitlist_confirmation
        assert result.signup is not None
        assert result.signup.role is EventRole.ALACRITY_DPS
        assert result.signup.flex_roles == (EventRole.DPS,)
        assert result.signup.assigned_role is EventRole.ALACRITY_DPS
        assert not result.signup.waitlisted
        # The whole point of editing over sign-out-and-rejoin: the original
        # signup time, and with it the seating priority, survives.
        assert result.signup.signed_up_at == original.signed_up_at

    async def test_edit_that_frees_a_seat_promotes_the_waitlist(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        waiting = await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.ALACRITY_HEAL,
            (),
        )
        assert waiting.waitlisted

        result = await apply_signup_edit(
            bot,
            event,
            occurrence,
            11,
            EventRole.DPS,
            (),
        )

        assert result.signup is not None
        assert result.signup.assigned_role is EventRole.DPS
        promoted = store.get_signup(occurrence.occurrence_id, 12)
        assert promoted is not None
        assert not promoted.waitlisted
        assert promoted.assigned_role is EventRole.ALACRITY_HEAL
        # The thread hears about the member the edit moved up, but not about
        # the editor, who reads their outcome in the ephemeral summary.
        channel.thread.send.assert_awaited_once()
        send = channel.thread.send.await_args
        assert send is not None
        assert "<@12>" in send.args[0]
        assert "<@11>" not in send.args[0]

    async def test_edit_that_would_cost_the_seat_requires_confirmation(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        await complete_signup(bot, event, occurrence, 12, EventRole.DPS, ())

        result = await apply_signup_edit(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_HEAL,
            (),
        )

        # Nothing may change until the member consents to losing the seat.
        assert result.needs_waitlist_confirmation
        assert result.signup is None
        stored = store.get_signup(occurrence.occurrence_id, 12)
        assert stored is not None
        assert stored.role is EventRole.DPS
        assert stored.assigned_role is EventRole.DPS
        assert not stored.waitlisted
        channel.thread.send.assert_not_awaited()

    async def test_confirmed_edit_waitlists_but_keeps_queue_priority(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        roster = [
            (11, EventRole.QUICKNESS_HEAL),
            (12, EventRole.DPS),
            (13, EventRole.DPS),
            (14, EventRole.DPS),
            (15, EventRole.ALACRITY_DPS),
        ]
        for user_id, role in roster:
            await complete_signup(bot, event, occurrence, user_id, role, ())
        waiting = await complete_signup(
            bot,
            event,
            occurrence,
            16,
            EventRole.DPS,
            (),
        )
        assert waiting.waitlisted

        result = await apply_signup_edit(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_HEAL,
            (),
            allow_waitlist=True,
        )

        # The editor's freed DPS seat goes to the waitlisted member behind
        # them.
        assert result.signup is not None
        assert result.signup.waitlisted
        assert result.signup.assigned_role is None
        assert result.signup.role is EventRole.QUICKNESS_HEAL
        assert [
            signup.discord_user_id for signup in result.update.promoted
        ] == [16]

        # Their original signup time still outranks anyone who joined later:
        # the next freed heal seat is theirs.
        removed, update = await remove_signup(bot, event, occurrence, 11)
        assert removed is not None
        assert [
            signup.discord_user_id for signup in update.promoted
        ] == [12]
        reseated = store.get_signup(occurrence.occurrence_id, 12)
        assert reseated is not None
        assert reseated.assigned_role is EventRole.QUICKNESS_HEAL

    async def test_waitlisted_member_edit_can_seat_them(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        waiting = await complete_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        assert waiting.waitlisted

        result = await apply_signup_edit(
            bot,
            event,
            occurrence,
            12,
            EventRole.DPS,
            (),
        )

        assert result.signup is not None
        assert not result.signup.waitlisted
        assert result.signup.assigned_role is EventRole.DPS
        # Seating themselves is the editor's own news; nobody else moved, so
        # the thread stays quiet.
        channel.thread.send.assert_not_awaited()

    async def test_edit_updates_an_enabled_auto_signup(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (),
        )
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_DPS,
            (),
        )

        await apply_signup_edit(
            bot,
            event,
            occurrence,
            11,
            EventRole.ALACRITY_DPS,
            (EventRole.DPS,),
        )

        auto = store.get_auto_signup(event.event_id, 11)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.YES
        assert auto.role is EventRole.ALACRITY_DPS
        assert auto.flex_roles == (EventRole.DPS,)

    async def test_edit_leaves_a_declined_auto_signup_alone(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (),
        )
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.NO,
            None,
            (),
        )

        await apply_signup_edit(
            bot,
            event,
            occurrence,
            11,
            EventRole.ALACRITY_DPS,
            (),
        )

        auto = store.get_auto_signup(event.event_id, 11)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.NO
        assert auto.role is None

    async def test_edit_rate_limit_allows_three_then_refills(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (),
        )
        edit_time = BEFORE_START
        for new_role in (
            EventRole.ALACRITY_DPS,
            EventRole.QUICKNESS_DPS,
            EventRole.ALACRITY_DPS,
        ):
            result = await apply_signup_edit(
                bot,
                event,
                occurrence,
                11,
                new_role,
                (),
                now=edit_time,
            )
            assert result.signup is not None

        with pytest.raises(ValueError, match="used all your signup edits"):
            await apply_signup_edit(
                bot,
                event,
                occurrence,
                11,
                EventRole.QUICKNESS_DPS,
                (),
                now=edit_time,
            )

        # One token returns after three hours (the event, start + 90m from
        # two hours after edit_time, is still running then) - and only one.
        refill_time = edit_time + timedelta(hours=3)
        refilled = await apply_signup_edit(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_DPS,
            (),
            now=refill_time,
        )
        assert refilled.signup is not None
        with pytest.raises(ValueError, match="used all your signup edits"):
            await apply_signup_edit(
                bot,
                event,
                occurrence,
                11,
                EventRole.ALACRITY_DPS,
                (),
                now=refill_time,
            )

    async def test_declined_confirmation_does_not_spend_an_edit(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        await complete_signup(bot, event, occurrence, 12, EventRole.DPS, ())

        # An edit that only reaches the waitlist confirmation mutates
        # nothing, so it must not drain the bucket either - four attempts in
        # a row all get the prompt instead of the rate limit.
        for _ in range(4):
            result = await apply_signup_edit(
                bot,
                event,
                occurrence,
                12,
                EventRole.QUICKNESS_HEAL,
                (),
                now=BEFORE_START,
            )
            assert result.needs_waitlist_confirmation

        stored = store.get_signup(occurrence.occurrence_id, 12)
        assert stored is not None
        assert stored.edit_tokens == 3.0

    async def test_edit_guards_reject_invalid_states(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)

        with pytest.raises(ValueError, match="not signed up"):
            await apply_signup_edit(
                bot,
                event,
                occurrence,
                99,
                EventRole.DPS,
                (),
            )

        await complete_signup(bot, event, occurrence, 11, EventRole.DPS, ())
        with pytest.raises(ValueError, match="already ended"):
            await apply_signup_edit(
                bot,
                event,
                occurrence,
                11,
                EventRole.QUICKNESS_DPS,
                (),
                now=START + timedelta(hours=3),
            )

        wvw_event, wvw_occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.WVW,
        )
        await complete_signup(bot, wvw_event, wvw_occurrence, 11, None, ())
        with pytest.raises(ValueError, match="no roles to edit"):
            await apply_signup_edit(
                bot,
                wvw_event,
                wvw_occurrence,
                11,
                EventRole.DPS,
                (),
            )


class TestRosterFullComposition:
    def test_fractal_full_requires_a_boon_heal_and_a_boon_dps(self) -> None:
        with_composition = [
            make_signup(1, EventRole.QUICKNESS_HEAL, EventRole.QUICKNESS_HEAL),
            make_signup(2, EventRole.ALACRITY_DPS, EventRole.ALACRITY_DPS),
            make_signup(3, EventRole.DPS, EventRole.DPS),
            make_signup(4, EventRole.DPS, EventRole.DPS),
            make_signup(5, EventRole.DPS, EventRole.DPS),
        ]
        assert is_roster_full(FRACTAL_CAPACITY, with_composition)

    def test_fractal_with_all_seats_but_no_boon_dps_is_not_full(self) -> None:
        # Every seat is taken, yet one boon has no source; the event must
        # keep reading as open rather than done.
        missing_boon_dps = [
            make_signup(1, EventRole.QUICKNESS_HEAL, EventRole.QUICKNESS_HEAL),
            make_signup(2, EventRole.DPS, EventRole.DPS),
            make_signup(3, EventRole.DPS, EventRole.DPS),
            make_signup(4, EventRole.DPS, EventRole.DPS),
            make_signup(5, EventRole.DPS, EventRole.DPS),
        ]
        assert not is_roster_full(FRACTAL_CAPACITY, missing_boon_dps)

    def test_raid_full_requires_two_boon_heals_and_two_boon_dps(self) -> None:
        one_boon_dps = [
            make_signup(1, EventRole.QUICKNESS_HEAL, EventRole.QUICKNESS_HEAL),
            make_signup(2, EventRole.ALACRITY_HEAL, EventRole.ALACRITY_HEAL),
            make_signup(3, EventRole.QUICKNESS_DPS, EventRole.QUICKNESS_DPS),
        ] + [
            make_signup(user_id, EventRole.DPS, EventRole.DPS)
            for user_id in range(4, 11)
        ]
        assert not is_roster_full(RAID_CAPACITY, one_boon_dps)

        two_boon_dps = [
            make_signup(1, EventRole.QUICKNESS_HEAL, EventRole.QUICKNESS_HEAL),
            make_signup(2, EventRole.ALACRITY_HEAL, EventRole.ALACRITY_HEAL),
            make_signup(3, EventRole.QUICKNESS_DPS, EventRole.QUICKNESS_DPS),
            make_signup(4, EventRole.ALACRITY_DPS, EventRole.ALACRITY_DPS),
        ] + [
            make_signup(user_id, EventRole.DPS, EventRole.DPS)
            for user_id in range(5, 11)
        ]
        assert is_roster_full(RAID_CAPACITY, two_boon_dps)

    async def test_the_last_seat_is_held_for_the_missing_boon(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # A healer and three plain DPS leave one DPS seat, and the fractal
        # still needs a boon DPS: a fourth plain DPS would take the last seat
        # and leave the boon with nobody to bring it.
        event, occurrence = await post_new_event(bot, store)
        roster = [
            (11, EventRole.QUICKNESS_HEAL),
            (12, EventRole.DPS),
            (13, EventRole.DPS),
            (14, EventRole.DPS),
        ]
        for user_id, role in roster:
            await complete_signup(bot, event, occurrence, user_id, role, ())

        plain = await complete_signup(
            bot, event, occurrence, 15, EventRole.DPS, ()
        )

        assert plain.waitlisted
        signups = store.get_signups(occurrence.occurrence_id)
        updated = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None
        assert (
            occurrence_status(event, updated, signups, BEFORE_START)
            is EventStatus.OPEN
        )
        fits = fitting_roles(event.capacity, signups)
        assert EventRole.DPS not in fits
        assert EventRole.ALACRITY_DPS in fits

        boon = await complete_signup(
            bot, event, occurrence, 16, EventRole.ALACRITY_DPS, ()
        )

        assert not boon.waitlisted
        assert boon.assigned_role is EventRole.ALACRITY_DPS
        signups = store.get_signups(occurrence.occurrence_id)
        updated = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None
        assert (
            occurrence_status(event, updated, signups, BEFORE_START)
            is EventStatus.FULL
        )

    async def test_boon_dps_cannot_take_the_healers_boons(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # A fractal's one heal seat needs a boon, and Support is not offered
        # there: a quickness and an alacrity DPS would use both, leaving a
        # heal seat no healer could ever take.
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_DPS, ()
        )

        second = await complete_signup(
            bot, event, occurrence, 12, EventRole.ALACRITY_DPS, ()
        )

        assert second.waitlisted
        healer = await complete_signup(
            bot, event, occurrence, 13, EventRole.ALACRITY_HEAL, ()
        )
        assert not healer.waitlisted
        assert healer.assigned_role is EventRole.ALACRITY_HEAL

    async def test_a_flexer_moves_onto_the_boon_to_make_room(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # The flexer's plain DPS seat is the last one the boon DPS could
        # have, so seating a later plain DPS moves them onto their boon flex
        # rather than waitlist the newcomer.
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.DPS,
            (EventRole.ALACRITY_DPS,),
        )
        for user_id, role in (
            (12, EventRole.QUICKNESS_HEAL),
            (13, EventRole.DPS),
            (14, EventRole.DPS),
        ):
            await complete_signup(bot, event, occurrence, user_id, role, ())
        flexer = store.get_signup(occurrence.occurrence_id, 11)
        assert flexer is not None
        assert flexer.assigned_role is EventRole.DPS

        newcomer = await complete_signup(
            bot, event, occurrence, 15, EventRole.DPS, ()
        )

        assert not newcomer.waitlisted
        flexer = store.get_signup(occurrence.occurrence_id, 11)
        assert flexer is not None
        assert flexer.assigned_role is EventRole.ALACRITY_DPS

    async def test_a_freed_seat_goes_to_who_can_cover_the_boon(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # Promotion holds the seat the same way: the plain DPS ahead in the
        # queue waits, and the boon DPS behind them takes it.
        event, occurrence = await post_new_event(bot, store)
        roster = [
            (11, EventRole.QUICKNESS_HEAL),
            (12, EventRole.ALACRITY_DPS),
            (13, EventRole.DPS),
            (14, EventRole.DPS),
            (15, EventRole.DPS),
            (16, EventRole.DPS),
            (17, EventRole.ALACRITY_DPS),
        ]
        for user_id, role in roster:
            await complete_signup(bot, event, occurrence, user_id, role, ())

        _, update = await remove_signup(bot, event, occurrence, 12)

        assert [signup.discord_user_id for signup in update.promoted] == [17]
        waiting = store.get_signup(occurrence.occurrence_id, 16)
        assert waiting is not None
        assert waiting.waitlisted

    async def test_dungeon_holds_two_dps_seats_for_its_boons(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot, store, category=EventCategory.DUNGEON
        )
        for user_id in (11, 12, 13):
            seated = await complete_signup(
                bot, event, occurrence, user_id, EventRole.DPS, ()
            )
            assert not seated.waitlisted

        fourth = await complete_signup(
            bot, event, occurrence, 14, EventRole.DPS, ()
        )

        assert fourth.waitlisted
        for user_id, role in (
            (15, EventRole.QUICKNESS_DPS),
            (16, EventRole.ALACRITY_DPS),
        ):
            boon = await complete_signup(
                bot, event, occurrence, user_id, role, ()
            )
            assert not boon.waitlisted
        assert is_roster_full(
            event.capacity, store.get_signups(occurrence.occurrence_id)
        )

    def test_a_roster_seated_short_still_takes_who_leaves_it_no_worse(
        self,
    ) -> None:
        # A healer and four plain DPS were seatable before the last seats were
        # held for the boons. That roster is one boon DPS short with no seat
        # to put one in; freeing a DPS seat must still let a boon DPS in,
        # and must not let a plain DPS take it back.
        seated = [(EventRole.QUICKNESS_HEAL,)] + [(EventRole.DPS,)] * 4
        assert roster_shortfall(FRACTAL_CAPACITY, seated) == 1

        one_freed = seated[:-1]
        assert roster_admits(
            FRACTAL_CAPACITY, one_freed, (EventRole.ALACRITY_DPS,)
        )
        assert not roster_admits(FRACTAL_CAPACITY, one_freed, (EventRole.DPS,))


class TestPvpComposition:
    def test_pvp_offers_only_dps_and_support(self) -> None:
        assert supported_roles(PVP_CAPACITY) == {
            EventRole.DPS,
            EventRole.SUPPORT,
        }

    def test_support_is_offered_nowhere_else(self) -> None:
        # Every other role-based category's heal seats are boon seats, so a
        # healer who brings no boon has no seat there.
        for category in (
            EventCategory.RAID,
            EventCategory.STRIKE,
            EventCategory.FRACTAL,
            EventCategory.DUNGEON,
        ):
            capacity = CATEGORY_CAPACITIES[category]
            assert EventRole.SUPPORT not in supported_roles(capacity)

    def test_a_support_and_four_dps_is_full(self) -> None:
        signups = [
            make_signup(1, EventRole.SUPPORT, EventRole.SUPPORT),
        ] + [
            make_signup(user_id, EventRole.DPS, EventRole.DPS)
            for user_id in range(2, 6)
        ]

        assert is_roster_full(PVP_CAPACITY, signups)
        assert fitting_roles(PVP_CAPACITY, signups) == []

    def test_five_dps_cannot_all_be_seated(self) -> None:
        assert roster_shortfall(PVP_CAPACITY, [(EventRole.DPS,)] * 5) is None
        assert (
            roster_shortfall(
                PVP_CAPACITY,
                [(EventRole.DPS,)] * 4 + [(EventRole.DPS, EventRole.SUPPORT)],
            )
            == 0
        )

    def test_a_support_counts_as_a_healer_without_a_boon(self) -> None:
        counts = count_roster(
            [make_signup(1, EventRole.SUPPORT, EventRole.SUPPORT)]
        )

        assert counts.healers == 1
        assert counts.boon_healers == 0
        assert counts.supports == 1
        assert counts.quickness == 0
        assert counts.alacrity == 0

    def test_a_category_change_drops_a_role_the_other_side_lacks(
        self,
    ) -> None:
        # A boon heal has no seat in PvP and a Support none in a raid, so
        # either one falls back to plain DPS, as any unsupported role does.
        assert normalize_stored_roles(
            PVP_CAPACITY,
            EventRole.QUICKNESS_HEAL,
            (EventRole.ALACRITY_HEAL,),
        ) == (EventRole.DPS, ())
        assert normalize_stored_roles(
            RAID_CAPACITY,
            EventRole.SUPPORT,
            (EventRole.DPS,),
        ) == (EventRole.DPS, ())


ROLE_BASED_CATEGORIES = (
    EventCategory.RAID,
    EventCategory.STRIKE,
    EventCategory.FRACTAL,
    EventCategory.DUNGEON,
    EventCategory.PVP,
)


def _assigned(roles: Sequence[EventRole]) -> list[EventSignup]:
    return [
        make_signup(user_id, role, role)
        for user_id, role in enumerate(roles, start=1)
    ]


def _within_caps(capacity: CategoryCapacity, roles: Sequence[EventRole]) -> bool:
    counts = count_roster(_assigned(roles))
    return (
        counts.healers <= (capacity.healers or 0)
        and counts.dps <= (capacity.dps or 0)
        and counts.quickness <= (capacity.quickness or 0)
        and counts.alacrity <= (capacity.alacrity or 0)
        and counts.supports <= capacity.supports
    )


def _full_rosters(capacity: CategoryCapacity) -> list[Counter[EventRole]]:
    # Every FULL roster the category has, by how many of each role it seats,
    # found by listing every roster of its size rather than by reasoning
    # about the caps.
    assert capacity.total is not None
    return [
        Counter(roles)
        for roles in combinations_with_replacement(EventRole, capacity.total)
        if _within_caps(capacity, roles)
        and is_roster_full(capacity, _assigned(roles))
    ]


class TestCompositionAcrossCategories:
    """The held seats, for 10-member and 5-member runs alike.

    A raid or strike seats two healers and eight DPS with two quickness and
    two alacrity between them; a fractal one healer and four DPS with one of
    each; a dungeon five DPS, two of them boon DPS; PvP four DPS and a
    Support.
    """

    @pytest.mark.parametrize("category", ROLE_BASED_CATEGORIES)
    def test_shortfall_matches_every_full_roster(
        self,
        category: EventCategory,
    ) -> None:
        # Checked against every roster the category can seat: a set of
        # members has no shortfall exactly when some FULL roster contains
        # them, so admission never turns away a member the run could still
        # use, nor seats one who would leave it unable to fill up.
        capacity = CATEGORY_CAPACITIES[category]
        assert capacity.total is not None
        full = _full_rosters(capacity)
        assert full
        for size in range(capacity.total + 1):
            for roles in combinations_with_replacement(EventRole, size):
                shortfall = roster_shortfall(
                    capacity, [(role,) for role in roles]
                )
                if not _within_caps(capacity, roles):
                    assert shortfall is None, roles
                    continue
                seated = Counter(roles)
                completable = any(
                    all(roster[role] >= count for role, count in seated.items())
                    for roster in full
                )
                assert (shortfall == 0) is completable, roles

    @pytest.mark.parametrize(
        ("category", "plain_dps", "rest"),
        [
            (
                EventCategory.RAID,
                6,
                (
                    EventRole.QUICKNESS_HEAL,
                    EventRole.ALACRITY_HEAL,
                    EventRole.QUICKNESS_DPS,
                    EventRole.ALACRITY_DPS,
                ),
            ),
            (
                EventCategory.STRIKE,
                6,
                (
                    EventRole.ALACRITY_HEAL,
                    EventRole.ALACRITY_HEAL,
                    EventRole.QUICKNESS_DPS,
                    EventRole.QUICKNESS_DPS,
                ),
            ),
            (
                EventCategory.FRACTAL,
                3,
                (EventRole.QUICKNESS_HEAL, EventRole.ALACRITY_DPS),
            ),
            (
                EventCategory.DUNGEON,
                3,
                (EventRole.QUICKNESS_DPS, EventRole.ALACRITY_DPS),
            ),
            (EventCategory.PVP, 4, (EventRole.SUPPORT,)),
        ],
    )
    async def test_plain_dps_stop_where_the_boons_need_the_seats(
        self,
        bot: Any,
        store: EventStore,
        category: EventCategory,
        plain_dps: int,
        rest: tuple[EventRole, ...],
    ) -> None:
        event, occurrence = await post_new_event(bot, store, category=category)
        user_ids = iter(range(11, 100))
        for _ in range(plain_dps):
            seated = await complete_signup(
                bot, event, occurrence, next(user_ids), EventRole.DPS, ()
            )
            assert not seated.waitlisted

        extra = await complete_signup(
            bot, event, occurrence, next(user_ids), EventRole.DPS, ()
        )

        assert extra.waitlisted
        for role in rest:
            seated = await complete_signup(
                bot, event, occurrence, next(user_ids), role, ()
            )
            assert not seated.waitlisted, role
            assert seated.assigned_role is role
        signups = store.get_signups(occurrence.occurrence_id)
        assert count_roster(signups).active == event.capacity.total
        assert is_roster_full(event.capacity, signups)

    @pytest.mark.parametrize(
        ("category", "boon_dps", "fits"),
        [
            # Ten-member runs: two quickness DPS take both quickness seats,
            # so both healers must bring alacrity, and an alacrity DPS would
            # take a boon one of them needs.
            (
                EventCategory.RAID,
                (EventRole.QUICKNESS_DPS, EventRole.QUICKNESS_DPS),
                {EventRole.DPS, EventRole.ALACRITY_HEAL},
            ),
            (
                EventCategory.STRIKE,
                (EventRole.ALACRITY_DPS, EventRole.ALACRITY_DPS),
                {EventRole.DPS, EventRole.QUICKNESS_HEAL},
            ),
            # One of each still leaves a quickness and an alacrity seat for
            # the two healers, and nothing for a third boon DPS.
            (
                EventCategory.RAID,
                (EventRole.QUICKNESS_DPS, EventRole.ALACRITY_DPS),
                {
                    EventRole.DPS,
                    EventRole.QUICKNESS_HEAL,
                    EventRole.ALACRITY_HEAL,
                },
            ),
            # Five-member runs: one boon DPS leaves the other boon for the
            # one healer.
            (
                EventCategory.FRACTAL,
                (EventRole.QUICKNESS_DPS,),
                {EventRole.DPS, EventRole.ALACRITY_HEAL},
            ),
            (
                EventCategory.FRACTAL,
                (EventRole.ALACRITY_DPS,),
                {EventRole.DPS, EventRole.QUICKNESS_HEAL},
            ),
            # No healer to save a boon for: the dungeon's boons are both DPS.
            (
                EventCategory.DUNGEON,
                (EventRole.QUICKNESS_DPS,),
                {EventRole.DPS, EventRole.ALACRITY_DPS},
            ),
        ],
    )
    def test_boon_dps_leave_the_healers_their_boons(
        self,
        category: EventCategory,
        boon_dps: tuple[EventRole, ...],
        fits: set[EventRole],
    ) -> None:
        capacity = CATEGORY_CAPACITIES[category]

        assert set(fitting_roles(capacity, _assigned(boon_dps))) == fits


class TestFittingRolesReshuffle:
    def test_boon_seat_held_by_flexer_still_fits(self) -> None:
        flexer = make_signup(
            11,
            EventRole.QUICKNESS_DPS,
            EventRole.QUICKNESS_DPS,
            flex_roles=(EventRole.DPS,),
        )
        # The quickness seat is occupied, but its holder can move aside, so a
        # rigid quickness signup still fits.
        assert EventRole.QUICKNESS_DPS in fitting_roles(
            FRACTAL_CAPACITY,
            [flexer],
        )

    def test_boon_seat_held_rigidly_does_not_fit(self) -> None:
        rigid = make_signup(
            11,
            EventRole.QUICKNESS_DPS,
            EventRole.QUICKNESS_DPS,
        )
        fits = fitting_roles(FRACTAL_CAPACITY, [rigid])
        assert EventRole.QUICKNESS_DPS not in fits
        assert EventRole.QUICKNESS_HEAL not in fits

    def test_rigid_boon_saturation_leaves_no_fitting_role_but_not_full(
        self,
    ) -> None:
        # Both boon caps and the DPS cap are saturated by rigid members while
        # the heal seats sit empty: nobody can join, yet the count-based FULL
        # status stays OPEN. Admission no longer seats a roster like this (the
        # third boon DPS would take a healer's boon), so it is only ever one
        # seated before that, and it must not read as full.
        signups = [
            make_signup(1, EventRole.QUICKNESS_DPS, EventRole.QUICKNESS_DPS),
            make_signup(2, EventRole.QUICKNESS_DPS, EventRole.QUICKNESS_DPS),
            make_signup(3, EventRole.ALACRITY_DPS, EventRole.ALACRITY_DPS),
            make_signup(4, EventRole.ALACRITY_DPS, EventRole.ALACRITY_DPS),
            make_signup(5, EventRole.DPS, EventRole.DPS),
            make_signup(6, EventRole.DPS, EventRole.DPS),
            make_signup(7, EventRole.DPS, EventRole.DPS),
            make_signup(8, EventRole.DPS, EventRole.DPS),
        ]
        assert fitting_roles(RAID_CAPACITY, signups) == []
        assert not is_roster_full(RAID_CAPACITY, signups)


class TestNotifyRosterUpdate:
    @staticmethod
    def promotion(discord_user_id: int) -> EventSignup:
        return EventSignup(
            occurrence_id=1,
            discord_user_id=discord_user_id,
            role=None,
            assigned_role=None,
            flex_roles=(),
            signed_up_at=BEFORE_START,
            waitlisted=False,
        )

    async def test_large_update_is_split_into_sendable_messages(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.GENERAL,
        )
        assert event.capacity.total is None
        channel.thread.send.reset_mock()
        # Switching a capped event to General promotes its whole waitlist in
        # one update, which does not fit in a single Discord message.
        update = RosterUpdate(
            promoted=tuple(
                self.promotion(10**17 + user_id) for user_id in range(120)
            ),
        )

        await notify_roster_update(bot, occurrence, update)

        contents = [
            call.args[0] for call in channel.thread.send.await_args_list
        ]
        assert len(contents) > 1
        assert all(len(content) <= 2_000 for content in contents)
        joined = "\n".join(contents)
        assert all(
            f"<@{10**17 + user_id}>" in joined for user_id in range(120)
        )

    async def test_one_failed_part_still_sends_the_rest(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        _, occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.GENERAL,
        )
        channel.thread.send.reset_mock()
        attempts = 0

        async def fail_the_first(content: str) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise forbidden_error(50001)

        channel.thread.send.side_effect = fail_the_first
        update = RosterUpdate(
            promoted=tuple(
                self.promotion(10**17 + user_id) for user_id in range(120)
            ),
        )
        parts = len(roster_update_messages(update))
        assert parts > 1

        # The first message is rejected; the rest are still attempted, so the
        # remaining members keep their notification.
        await notify_roster_update(bot, occurrence, update)

        assert channel.thread.send.await_count == parts

    async def test_split_notification_logs_carry_no_message_body(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _, occurrence = await post_new_event(
            bot,
            store,
            category=EventCategory.GENERAL,
        )
        channel.thread.send = AsyncMock(side_effect=forbidden_error(50001))
        update = RosterUpdate(
            promoted=tuple(
                self.promotion(10**17 + user_id) for user_id in range(120)
            ),
        )

        with caplog.at_level("DEBUG"):
            await notify_roster_update(bot, occurrence, update)

        # The failure path reports counts and the exception type only; the
        # rendered announcement never reaches the log.
        for content in roster_update_messages(update):
            assert content not in caplog.text
        assert "Forbidden" in caplog.text


class TestMergeRosterUpdates:
    def test_chains_role_changes_and_drops_identity_chains(self) -> None:
        first = RosterUpdate(
            reassigned=(
                RoleChange(
                    discord_user_id=11,
                    old_role=EventRole.QUICKNESS_DPS,
                    new_role=EventRole.DPS,
                ),
            ),
        )
        second = RosterUpdate(
            reassigned=(
                RoleChange(
                    discord_user_id=11,
                    old_role=EventRole.DPS,
                    new_role=EventRole.ALACRITY_DPS,
                ),
                RoleChange(
                    discord_user_id=12,
                    old_role=EventRole.ALACRITY_HEAL,
                    new_role=EventRole.QUICKNESS_HEAL,
                ),
            ),
        )
        third = RosterUpdate(
            reassigned=(
                RoleChange(
                    discord_user_id=12,
                    old_role=EventRole.QUICKNESS_HEAL,
                    new_role=EventRole.ALACRITY_HEAL,
                ),
            ),
        )

        merged = merge_roster_updates([first, second, third])

        # 11's moves collapse to first-old -> last-new; 12 ended where they
        # started, so announcing them would be noise.
        assert merged.reassigned == (
            RoleChange(
                discord_user_id=11,
                old_role=EventRole.QUICKNESS_DPS,
                new_role=EventRole.ALACRITY_DPS,
            ),
        )
        assert merged.promoted == ()

    def test_promotion_followed_by_reassignment_stays_one_promotion(
        self,
    ) -> None:
        promoted = make_signup(
            11,
            EventRole.QUICKNESS_DPS,
            EventRole.QUICKNESS_DPS,
        )
        first = RosterUpdate(promoted=(promoted,))
        second = RosterUpdate(
            reassigned=(
                RoleChange(
                    discord_user_id=11,
                    old_role=EventRole.QUICKNESS_DPS,
                    new_role=EventRole.DPS,
                ),
            ),
        )

        merged = merge_roster_updates([first, second])

        # The member never saw their intermediate seat, so the announcement
        # is a single promotion at the final one.
        assert merged.reassigned == ()
        assert len(merged.promoted) == 1
        assert merged.promoted[0].assigned_role is EventRole.DPS

    def test_users_removed_later_in_the_batch_are_dropped(self) -> None:
        update = RosterUpdate(
            reassigned=(
                RoleChange(
                    discord_user_id=12,
                    old_role=EventRole.QUICKNESS_DPS,
                    new_role=EventRole.DPS,
                ),
            ),
            promoted=(make_signup(11, EventRole.DPS, EventRole.DPS),),
        )

        merged = merge_roster_updates([update], removed_user_ids=[11, 12])

        assert not merged.has_changes


class TestApplyAutoSignups:
    async def test_applies_stored_yes_choices_with_roles(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        store.set_auto_signup(
            event.event_id,
            12,
            AutoSignupChoice.NO,
            EventRole.DPS,
            (),
        )
        store.set_auto_signup(
            event.event_id,
            13,
            AutoSignupChoice.YES,
            None,
            (),
        )

        applied = apply_auto_signups(bot, event, occurrence)

        assert applied == 1
        signups = store.get_signups(occurrence.occurrence_id)
        assert [signup.discord_user_id for signup in signups] == [11]
        assert signups[0].assigned_role is EventRole.QUICKNESS_HEAL

    async def test_skips_users_who_are_already_signed_up(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.DPS,
            (),
        )
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        assert apply_auto_signups(bot, event, occurrence) == 0

    async def test_auto_signup_can_reshuffle_earlier_entries(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_DPS,
            (EventRole.DPS,),
        )
        store.set_auto_signup(
            event.event_id,
            12,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_DPS,
            (),
        )

        applied = apply_auto_signups(bot, event, occurrence)

        # The flexible entry yields the quickness seat to the rigid one, the
        # same admission a pair of live signups would get.
        assert applied == 2
        seats = {
            signup.discord_user_id: signup.assigned_role
            for signup in store.get_signups(occurrence.occurrence_id)
            if not signup.waitlisted
        }
        assert seats == {
            11: EventRole.DPS,
            12: EventRole.QUICKNESS_DPS,
        }

    async def test_auto_signup_that_cannot_fit_is_waitlisted(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        store.set_auto_signup(
            event.event_id,
            12,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (),
        )

        applied = apply_auto_signups(bot, event, occurrence)

        assert applied == 2
        by_user = {
            signup.discord_user_id: signup
            for signup in store.get_signups(occurrence.occurrence_id)
        }
        assert not by_user[11].waitlisted
        assert by_user[12].waitlisted
        assert by_user[12].assigned_role is None

    async def test_invalid_auto_signup_role_is_normalized_after_category_change(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        event = replace(event, category=EventCategory.DUNGEON)
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (),
        )

        assert apply_auto_signups(bot, event, occurrence) == 1

        signup = store.get_signup(occurrence.occurrence_id, 11)
        assert signup is not None
        assert not signup.waitlisted
        assert signup.role is EventRole.DPS
        assert signup.assigned_role is EventRole.DPS
        stored = store.get_auto_signup(event.event_id, 11)
        assert stored is not None
        assert stored.role is EventRole.DPS
        assert stored.flex_roles == ()

    async def test_role_normalization_console_log_redacts_registered_secrets(
        self,
        bot: Any,
        store: EventStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        event = replace(event, category=EventCategory.DUNGEON)
        secret = EventRole.QUICKNESS_HEAL.value
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (),
        )
        root_logger = logging.getLogger()
        app_logger = logging.getLogger("gw2bot")
        previous_handlers = list(root_logger.handlers)
        previous_root_level = root_logger.level
        previous_app_level = app_logger.level
        try:
            configure_logging(True, SecretRegistry((secret,)))

            assert apply_auto_signups(bot, event, occurrence) == 1

            console = capsys.readouterr().err
        finally:
            for handler in list(root_logger.handlers):
                root_logger.removeHandler(handler)
                handler.close()
            for handler in previous_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(previous_root_level)
            app_logger.setLevel(previous_app_level)

        assert "Normalized automatic signup roles" in console
        assert "[REDACTED]" in console
        assert secret not in console


class TestDisableAutoSignup:
    async def _seed_next(
        self,
        bot: Any,
        store: EventStore,
        user_ids: tuple[int, ...] = (11,),
    ) -> Any:
        # Mirrors what _create_next_occurrence leaves behind: a later, unposted
        # occurrence whose roster came entirely from apply_auto_signups.
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        for user_id in user_ids:
            store.set_auto_signup(
                event.event_id,
                user_id,
                AutoSignupChoice.YES,
                EventRole.QUICKNESS_HEAL,
                (),
            )
        following = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )
        apply_auto_signups(bot, event, following)
        return event, occurrence, following

    async def test_stores_the_choice(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence, _ = await self._seed_next(bot, store)

        disable_auto_signup(bot, event, occurrence, 11)

        stored = store.get_auto_signup(event.event_id, 11)
        assert stored is not None
        assert stored.choice is AutoSignupChoice.NO

    async def test_withdraws_the_seat_on_an_unposted_next_occurrence(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # The regression: the next occurrence can be seeded from the still
        # enabled preference before the choice lands, leaving the member on a
        # roster they were just told they would not be on.
        event, occurrence, following = await self._seed_next(bot, store)

        result = disable_auto_signup(bot, event, occurrence, 11)

        assert store.get_signup(following.occurrence_id, 11) is None
        assert [
            withdrawn.occurrence_id for withdrawn in result.withdrawn
        ] == [following.occurrence_id]
        assert result.still_seated == ()

    async def test_withdrawing_promotes_the_seeded_waitlist(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # Both entries want the only quickness heal seat, so the second is
        # waitlisted; freeing the seat has to hand it over.
        event, occurrence, following = await self._seed_next(
            bot,
            store,
            (11, 12),
        )
        assert store.get_signups(following.occurrence_id)[1].waitlisted

        disable_auto_signup(bot, event, occurrence, 11)

        remaining = store.get_signups(following.occurrence_id)
        assert [signup.discord_user_id for signup in remaining] == [12]
        assert not remaining[0].waitlisted
        assert remaining[0].assigned_role is EventRole.QUICKNESS_HEAL

    async def test_keeps_and_reports_a_seat_on_a_posted_occurrence(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # A posted occurrence's roster can hold deliberate signups, so the seat
        # stands and the caller is told about it rather than the member being
        # unseated on a guess.
        event, occurrence, following = await self._seed_next(bot, store)
        posted = await post_occurrence(bot, event, following, BEFORE_START)

        result = disable_auto_signup(bot, event, occurrence, 11)

        assert store.get_signup(posted.occurrence_id, 11) is not None
        assert result.withdrawn == ()
        assert [
            seated.occurrence_id for seated in result.still_seated
        ] == [posted.occurrence_id]

    async def test_leaves_the_current_occurrence_alone(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        await complete_signup(bot, event, occurrence, 11, EventRole.DPS, ())
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        result = disable_auto_signup(bot, event, occurrence, 11)

        assert store.get_signup(occurrence.occurrence_id, 11) is not None
        assert result.withdrawn == ()
        assert result.still_seated == ()


class TestRefreshOccurrenceMessage:
    async def test_a_refresh_leaves_the_role_ping_alone(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The roles are pinged once, when the post goes up. A refresh only
        # re-renders the embed, so it must not touch the content - editing it
        # would re-notify every one of those roles on every signup.
        event = create_event(store, ping_role_ids=(11,))
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)

        await refresh_occurrence_message(bot, event, posted, BEFORE_START)

        edit = channel.partial_message.edit.await_args
        assert edit is not None
        assert "content" not in edit.kwargs

    async def test_status_transition_renames_thread_and_persists(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        during_event = START + timedelta(minutes=10)

        status = await refresh_occurrence_message(
            bot,
            event,
            occurrence,
            during_event,
        )

        assert status is EventStatus.ONGOING
        updated = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None
        assert updated.status is EventStatus.ONGOING
        channel.thread.edit.assert_awaited_once()
        rename = channel.thread.edit.await_args
        assert rename is not None
        assert rename.kwargs["name"].startswith("🟡 |")

    async def test_over_transition_seeds_next_recurring_occurrence(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # A refresh driven by a roster change (not the scheduler) can be the one
        # that crosses into OVER when it lands just before start + duration. The
        # scheduler seeds the next occurrence before an OVER transition; this
        # path must do the same, or the recurring series ends silently once the
        # occurrence drops out of the unfinished set.
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        after_end = START + timedelta(minutes=90)
        assert len(store.get_event_occurrences(event.event_id)) == 1

        status = await refresh_occurrence_message(
            bot,
            event,
            occurrence,
            after_end,
        )

        assert status is EventStatus.OVER
        occurrences = store.get_event_occurrences(event.event_id)
        assert len(occurrences) == 2
        seeded = next(
            item
            for item in occurrences
            if item.occurrence_id != occurrence.occurrence_id
        )
        assert seeded.start_time == START + timedelta(days=1)

    async def test_over_transition_does_not_seed_a_non_repeating_event(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        after_end = START + timedelta(minutes=90)

        status = await refresh_occurrence_message(
            bot,
            event,
            occurrence,
            after_end,
        )

        assert status is EventStatus.OVER
        # A one-off event has no successor to seed.
        assert len(store.get_event_occurrences(event.event_id)) == 1

    async def test_unchanged_status_does_not_rename_the_thread(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)

        status = await refresh_occurrence_message(
            bot,
            event,
            occurrence,
            BEFORE_START,
        )

        assert status is EventStatus.OPEN
        channel.thread.edit.assert_not_awaited()

    async def test_failed_thread_rename_defers_status_for_retry(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        during_event = START + timedelta(minutes=10)
        channel.thread.edit = AsyncMock(side_effect=forbidden_error(50001))

        status = await refresh_occurrence_message(
            bot,
            event,
            occurrence,
            during_event,
        )

        # The transition must not be committed while the thread name is still
        # stale, or the scheduler would stop retrying the rename.
        assert status is EventStatus.OPEN
        updated = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None
        assert updated.status is EventStatus.OPEN
        assert updated.needs_refresh
        assert updated.occurrence_id in {
            live.occurrence_id
            for live in store.get_posted_unfinished_occurrences()
        }

        # Once the thread rename succeeds, the transition is committed and the
        # dirty flag cleared.
        channel.thread.edit = AsyncMock()
        retry = await refresh_occurrence_message(
            bot,
            event,
            updated,
            during_event,
        )

        assert retry is EventStatus.ONGOING
        committed = store.get_occurrence(occurrence.occurrence_id)
        assert committed is not None
        assert committed.status is EventStatus.ONGOING
        assert not committed.needs_refresh
        channel.thread.edit.assert_awaited_once()

    async def test_failed_message_edit_keeps_status_for_retry(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        after_end = START + timedelta(hours=3)
        channel.partial_message.edit = AsyncMock(
            side_effect=forbidden_error(50001)
        )

        status = await refresh_occurrence_message(
            bot,
            event,
            occurrence,
            after_end,
        )

        # The transition to OVER must not be persisted when the public
        # message could not be refreshed, so the scheduler keeps retrying.
        assert status is EventStatus.OPEN
        updated = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None
        assert updated.status is EventStatus.OPEN
        assert updated.needs_refresh
        assert updated.occurrence_id in {
            live.occurrence_id
            for live in store.get_posted_unfinished_occurrences()
        }
        channel.thread.edit.assert_not_awaited()

    async def test_failed_refresh_marks_dirty_when_status_unchanged(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        channel.partial_message.edit = AsyncMock(
            side_effect=forbidden_error(50001)
        )

        # A roster change that leaves the status OPEN but fails to edit the
        # message must still record dirty state so the scheduler retries.
        status = await refresh_occurrence_message(
            bot,
            event,
            occurrence,
            BEFORE_START,
        )

        assert status is EventStatus.OPEN
        updated = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None
        assert updated.needs_refresh

    async def test_successful_refresh_clears_dirty_flag(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        store.set_occurrence_needs_refresh(occurrence.occurrence_id, True)
        dirty = store.get_occurrence(occurrence.occurrence_id)
        assert dirty is not None and dirty.needs_refresh

        await refresh_occurrence_message(bot, event, dirty, BEFORE_START)

        cleared = store.get_occurrence(occurrence.occurrence_id)
        assert cleared is not None
        assert not cleared.needs_refresh
        channel.partial_message.edit.assert_awaited()

    async def test_forced_rename_updates_thread_without_status_change(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)

        # An edit that reschedules the occurrence keeps the OPEN status but must
        # still rename the thread, whose name encodes the date and time.
        status = await refresh_occurrence_message(
            bot,
            event,
            occurrence,
            BEFORE_START,
            force_thread_rename=True,
        )

        assert status is EventStatus.OPEN
        channel.thread.edit.assert_awaited_once()
        rename = channel.thread.edit.await_args
        assert rename is not None
        assert rename.kwargs["name"].startswith("🟢 |")

    async def test_forced_rename_failure_recovers_on_scheduler_retry(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        channel.thread.edit = AsyncMock(side_effect=forbidden_error(50001))

        # An edit forces a rename (status unchanged) but the rename fails
        # transiently, so the occurrence is left dirty.
        await refresh_occurrence_message(
            bot,
            event,
            occurrence,
            BEFORE_START,
            force_thread_rename=True,
        )
        dirty = store.get_occurrence(occurrence.occurrence_id)
        assert dirty is not None
        assert dirty.needs_refresh

        # The scheduler retry does NOT pass force_thread_rename, so the dirty
        # flag itself must trigger the rename; otherwise the thread name would
        # be cleared as clean while still stale.
        channel.thread.edit = AsyncMock()
        await refresh_occurrence_message(bot, event, dirty, BEFORE_START)

        channel.thread.edit.assert_awaited_once()
        cleared = store.get_occurrence(occurrence.occurrence_id)
        assert cleared is not None
        assert not cleared.needs_refresh


class TestRepostOccurrence:
    async def test_reposts_to_new_channel_and_readds_members(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread

        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        for user_id in (11, 12):
            store.add_signup(
                occurrence_id=posted.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        reposted = await repost_occurrence(bot, moved, posted)
        assert reposted is not None

        # Old message and its thread deleted, fresh one sent in the new
        # channel, and every existing signup re-added to the new thread.
        old_channel.partial_message.delete.assert_awaited_once()
        old_channel.thread.delete.assert_awaited_once()
        assert len(new_channel.sent) == 1
        assert reposted.thread_id == 888
        assert new_channel.thread.add_user.await_count == 2
        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.thread_id == 888

    async def test_repost_survives_a_failed_old_message_delete(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        old_channel.partial_message.delete = AsyncMock(
            side_effect=forbidden_error(50001)
        )
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread

        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        reposted = await repost_occurrence(bot, moved, posted)
        assert reposted is not None

        # A failed delete of the old post must not stop the move from posting
        # into the new channel, nor stop the old thread from being cleaned up.
        assert len(new_channel.sent) == 1
        assert reposted.thread_id == 888
        old_channel.thread.delete.assert_awaited_once()


    async def test_repost_keeps_the_old_post_when_the_new_post_fails(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread

        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        new_channel.send_error = forbidden_error(50001)

        with pytest.raises(discord.HTTPException):
            await repost_occurrence(bot, moved, posted)

        # The new post never went out, so the old one must still be live and
        # still referenced. Deleting it first would strand the occurrence on a
        # dead message id and cost the event its only public post.
        old_channel.partial_message.delete.assert_not_awaited()
        old_channel.thread.delete.assert_not_awaited()
        stored = store.get_occurrence(posted.occurrence_id)
        assert stored is not None
        assert stored.message_id == posted.message_id
        assert stored.thread_id == posted.thread_id


class TestRebalanceOccurrenceRoster:
    def seat(
        self,
        store: EventStore,
        occurrence_id: int,
        user_id: int,
        role: EventRole | None,
        assigned_role: EventRole | None,
        waitlisted: bool = False,
    ) -> None:
        store.add_signup(
            occurrence_id=occurrence_id,
            discord_user_id=user_id,
            role=role,
            assigned_role=assigned_role,
            flex_roles=(),
            waitlisted=waitlisted,
        )

    def test_role_less_roster_falls_back_to_dps_and_waitlists(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.WVW)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        for user_id in range(1, 8):
            self.seat(store, occurrence.occurrence_id, user_id, None, None)
        fractal = store.update_event(
            event_id=event.event_id,
            category=EventCategory.FRACTAL,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        changed, _ = rebalance_occurrence_roster(bot, fractal, occurrence)

        assert changed == 7
        signups = store.get_signups(occurrence.occurrence_id)
        admitted = [signup for signup in signups if not signup.waitlisted]
        # Fractal seats 4 DPS, one of them a boon DPS, so three plain DPS fit;
        # the role-less WvW roster would otherwise read as zero DPS and keep
        # admitting past capacity.
        assert [signup.discord_user_id for signup in admitted] == [1, 2, 3]
        assert all(
            signup.assigned_role is EventRole.DPS for signup in admitted
        )
        assert not is_roster_full(fractal.capacity, signups)
        # A further DPS no longer fits, so the overfill is closed.
        assert EventRole.DPS not in fitting_roles(fractal.capacity, signups)

    def test_dungeon_rebalance_persists_normalized_signup_roles(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.FRACTAL)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        self.seat(
            store,
            occurrence.occurrence_id,
            1,
            EventRole.QUICKNESS_HEAL,
            EventRole.QUICKNESS_HEAL,
        )
        dungeon = store.update_event(
            event_id=event.event_id,
            category=EventCategory.DUNGEON,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        changed, _ = rebalance_occurrence_roster(bot, dungeon, occurrence)

        assert changed == 1
        signup = store.get_signup(occurrence.occurrence_id, 1)
        assert signup is not None
        assert signup.role is EventRole.DPS
        assert signup.flex_roles == ()
        assert signup.assigned_role is EventRole.DPS
        assert not signup.waitlisted
        assert set(fitting_roles(dungeon.capacity, [signup])) == {
            EventRole.DPS,
            EventRole.QUICKNESS_DPS,
            EventRole.ALACRITY_DPS,
        }

    def test_moving_to_general_seats_the_whole_waitlist(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.FRACTAL)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        for user_id in range(1, 5):
            self.seat(
                store,
                occurrence.occurrence_id,
                user_id,
                EventRole.DPS,
                EventRole.DPS,
            )
        for user_id in range(5, 9):
            self.seat(
                store,
                occurrence.occurrence_id,
                user_id,
                EventRole.DPS,
                None,
                waitlisted=True,
            )
        general = store.update_event(
            event_id=event.event_id,
            category=EventCategory.GENERAL,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        rebalance_occurrence_roster(bot, general, occurrence)

        signups = store.get_signups(occurrence.occurrence_id)
        # No cap left to hold anyone back, and no roles left to assign.
        assert not any(signup.waitlisted for signup in signups)
        assert all(signup.assigned_role is None for signup in signups)
        assert not is_roster_full(general.capacity, signups)

    def resize(self, store: EventStore, event: Any, cap: int | None) -> Any:
        return store.update_event(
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
            max_participants=cap,
        )

    def test_lowering_a_headcount_cap_waitlists_the_latest_signups(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.OPEN_WORLD)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        for user_id in range(1, 6):
            self.seat(store, occurrence.occurrence_id, user_id, None, None)

        changed, update = rebalance_occurrence_roster(
            bot,
            self.resize(store, event, 3),
            occurrence,
        )

        assert changed == 2
        assert not update.has_changes
        signups = store.get_signups(occurrence.occurrence_id)
        # First come, first served: the earliest three keep their seats.
        assert [
            signup.discord_user_id
            for signup in signups
            if not signup.waitlisted
        ] == [1, 2, 3]

    def test_raising_a_headcount_cap_promotes_the_waitlist(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event = create_event(
            store,
            category=EventCategory.STORY,
            max_participants=2,
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        for user_id in range(1, 3):
            self.seat(store, occurrence.occurrence_id, user_id, None, None)
        for user_id in range(3, 6):
            self.seat(
                store,
                occurrence.occurrence_id,
                user_id,
                None,
                None,
                waitlisted=True,
            )

        changed, update = rebalance_occurrence_roster(
            bot,
            self.resize(store, event, 4),
            occurrence,
        )

        assert changed == 2
        assert [signup.discord_user_id for signup in update.promoted] == [
            3,
            4,
        ]
        waitlisted = [
            signup.discord_user_id
            for signup in store.get_signups(occurrence.occurrence_id)
            if signup.waitlisted
        ]
        assert waitlisted == [5]

    def test_shrinking_capacity_waitlists_the_overflow_in_signup_order(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.RAID)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        # A full raid roster: 2 healers and 8 DPS.
        self.seat(
            store,
            occurrence.occurrence_id,
            1,
            EventRole.QUICKNESS_HEAL,
            EventRole.QUICKNESS_HEAL,
        )
        self.seat(
            store,
            occurrence.occurrence_id,
            2,
            EventRole.ALACRITY_HEAL,
            EventRole.ALACRITY_HEAL,
        )
        for user_id in range(3, 11):
            self.seat(
                store,
                occurrence.occurrence_id,
                user_id,
                EventRole.DPS,
                EventRole.DPS,
            )
        fractal = store.update_event(
            event_id=event.event_id,
            category=EventCategory.FRACTAL,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        rebalance_occurrence_roster(bot, fractal, occurrence)

        signups = store.get_signups(occurrence.occurrence_id)
        seats = {
            signup.discord_user_id: signup.assigned_role
            for signup in signups
            if not signup.waitlisted
        }
        # Fractal seats 1 healer and 4 DPS. User 1 keeps the only heal seat.
        # User 2 was the second healer and no longer fits as one, so rather than
        # being waitlisted they take the DPS fallback. That plus users 3-4
        # fills the plain DPS seats; the last is held for the boon DPS the
        # roster lacks, so the remaining DPS drop to the waitlist in sign-up
        # order.
        assert seats == {
            1: EventRole.QUICKNESS_HEAL,
            2: EventRole.DPS,
            3: EventRole.DPS,
            4: EventRole.DPS,
        }
        assert [
            signup.discord_user_id for signup in signups if signup.waitlisted
        ] == [5, 6, 7, 8, 9, 10]
        assert len(signups) == 10
        # The held seat is still open, so the event keeps reading as open.
        assert not is_roster_full(fractal.capacity, signups)

    def test_moving_to_a_role_less_category_clears_the_assignments(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event = create_event(store, category=EventCategory.FRACTAL)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        self.seat(
            store,
            occurrence.occurrence_id,
            1,
            EventRole.QUICKNESS_HEAL,
            EventRole.QUICKNESS_HEAL,
        )
        self.seat(
            store,
            occurrence.occurrence_id,
            2,
            EventRole.DPS,
            None,
            waitlisted=True,
        )
        wvw = store.update_event(
            event_id=event.event_id,
            category=EventCategory.WVW,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        rebalance_occurrence_roster(bot, wvw, occurrence)

        signups = store.get_signups(occurrence.occurrence_id)
        # WvW seats plain headcount, so assignments are dropped and the
        # waitlisted DPS gets a seat (50 slots, 2 signups).
        assert all(signup.assigned_role is None for signup in signups)
        assert all(not signup.waitlisted for signup in signups)
        # The role preferences survive, so switching back can honour them.
        assert [signup.role for signup in signups] == [
            EventRole.QUICKNESS_HEAL,
            EventRole.DPS,
        ]


class TestRefreshRetiredPosts:
    async def test_renders_every_kept_run_past_a_failed_roster_read(
        self,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The rows are already retired when this runs, so a roster it cannot
        # read must cost that post its final render and nothing else - not
        # the posts after it, and not the reply the commander is waiting on.
        bot = cast(Any, FakeBot(store, channel))
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        first = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(first.occurrence_id, 1234, 555, 777)
        second = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )
        store.set_occurrence_message(second.occurrence_id, 1234, 556, 778)
        kept = store.get_event_occurrences(event.event_id)
        real_get_signups = store.get_signups

        def refuse_first_roster(occurrence_id: int) -> Any:
            if occurrence_id == first.occurrence_id:
                raise SQLAlchemyError("the roster could not be read")
            return real_get_signups(occurrence_id)

        store.get_signups = refuse_first_roster  # type: ignore[method-assign]
        try:
            refreshed = await refresh_retired_posts(
                bot,
                event,
                kept,
                START + timedelta(days=2),
            )
        finally:
            store.get_signups = real_get_signups  # type: ignore[method-assign]

        assert refreshed == 1
        channel.partial_message.edit.assert_awaited_once()

    async def test_renders_every_kept_run_past_a_refused_edit(
        self,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        bot = cast(Any, FakeBot(store, channel))
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        for index in range(2):
            occurrence = store.create_occurrence(
                event.event_id,
                START + timedelta(days=index),
            )
            store.set_occurrence_message(
                occurrence.occurrence_id,
                1234,
                555 + index,
                777 + index,
            )
        kept = store.get_event_occurrences(event.event_id)
        channel.partial_message.edit = AsyncMock(
            side_effect=[forbidden_error(50013), None]
        )

        refreshed = await refresh_retired_posts(
            bot,
            event,
            kept,
            START + timedelta(days=2),
        )

        # The refusal is logged and the run after it is still rendered.
        assert refreshed == 1
        assert channel.partial_message.edit.await_count == 2


class TestSplitEventHistory:
    def test_keeps_the_finished_runs_and_removes_the_rest(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        finished = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(finished.occurrence_id, 1234, 555, 777)
        upcoming = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )
        store.set_occurrence_message(upcoming.occurrence_id, 1234, 556, 778)
        occurrences = store.get_event_occurrences(event.event_id)

        kept, removed = split_event_history(
            event,
            occurrences,
            START + timedelta(hours=3),
        )

        assert [occurrence.occurrence_id for occurrence in kept] == [
            finished.occurrence_id
        ]
        assert [occurrence.occurrence_id for occurrence in removed] == [
            upcoming.occurrence_id
        ]

    def test_keeps_a_run_retired_before_its_end_time(
        self,
        store: EventStore,
    ) -> None:
        # A post someone deleted by hand retires its run as OVER while the
        # clock still says it is running; the stored status decides.
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.set_occurrence_status(
            occurrence.occurrence_id,
            EventStatus.OVER,
        )
        occurrences = store.get_event_occurrences(event.event_id)

        kept, removed = split_event_history(event, occurrences, BEFORE_START)

        assert [occurrence.occurrence_id for occurrence in kept] == [
            occurrence.occurrence_id
        ]
        assert removed == []

    def test_removes_a_finished_run_that_never_reached_a_message(
        self,
        store: EventStore,
    ) -> None:
        # There is no post to keep, and a pending row left behind would be
        # posted by the next maintenance pass - a fresh message for an event
        # that has just been deleted.
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        unposted = store.create_occurrence(event.event_id, START)
        occurrences = store.get_event_occurrences(event.event_id)

        kept, removed = split_event_history(
            event,
            occurrences,
            START + timedelta(hours=3),
        )

        assert kept == []
        assert [occurrence.occurrence_id for occurrence in removed] == [
            unposted.occurrence_id
        ]

    def test_removes_an_ongoing_run(self, store: EventStore) -> None:
        # A run in progress is still to be finished, so deleting the event
        # calls it off rather than keeping it as history.
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, START)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.set_occurrence_status(
            occurrence.occurrence_id,
            EventStatus.ONGOING,
        )
        occurrences = store.get_event_occurrences(event.event_id)

        kept, removed = split_event_history(
            event,
            occurrences,
            START + timedelta(minutes=10),
        )

        assert kept == []
        assert [occurrence.occurrence_id for occurrence in removed] == [
            occurrence.occurrence_id
        ]


class TestDeleteEventPosts:
    async def test_deletes_posted_messages_and_skips_unposted(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store)
        posted = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, posted, BEFORE_START)
        unposted = store.create_occurrence(event.event_id, event.start_time)
        occurrences = store.get_event_occurrences(event.event_id)

        deleted = await delete_event_posts(bot, event, occurrences)

        # Only the posted occurrence has a message to remove, and its thread
        # is deleted separately since it does not disappear on its own.
        assert deleted == 1
        assert unposted.message_id is None
        channel.partial_message.delete.assert_awaited_once()
        channel.thread.delete.assert_awaited_once()

    async def test_deletes_each_post_through_the_channel_it_was_posted_to(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread

        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        old = store.create_occurrence(event.event_id, START)
        await post_occurrence(bot, event, old, BEFORE_START)
        store.set_occurrence_status(old.occurrence_id, EventStatus.OVER)
        # The event is moved to another channel. A channel edit only re-posts
        # the live occurrences, so this finished post stays behind in the old
        # channel while event.channel_id moves on.
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        new_start = START + timedelta(days=1)
        new = store.create_occurrence(moved.event_id, new_start)
        await post_occurrence(bot, moved, new, new_start - timedelta(hours=1))
        occurrences = store.get_event_occurrences(moved.event_id)

        deleted = await delete_event_posts(bot, moved, occurrences)

        # Both posts are removed, each through the channel it actually lives in.
        # Addressing the old one through the event's current channel returns
        # NotFound and would leave it visible forever once the rows are gone.
        # Both threads are removed too, since neither disappears on its own.
        assert deleted == 2
        old_channel.partial_message.delete.assert_awaited_once()
        new_channel.partial_message.delete.assert_awaited_once()
        old_channel.thread.delete.assert_awaited_once()
        new_channel.thread.delete.assert_awaited_once()

    async def test_an_unresolvable_channel_does_not_strand_the_others(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread

        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        old = store.create_occurrence(event.event_id, START)
        await post_occurrence(bot, event, old, BEFORE_START)
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        new_start = START + timedelta(days=1)
        new = store.create_occurrence(moved.event_id, new_start)
        await post_occurrence(bot, moved, new, new_start - timedelta(hours=1))
        # The old channel is gone (deleted by a moderator, say).
        del bot._channels[old_channel.id]
        occurrences = store.get_event_occurrences(moved.event_id)

        deleted = await delete_event_posts(bot, moved, occurrences)

        # The post in the surviving channel is still removed, thread included.
        # The old occurrence's channel could not be resolved at all, so its
        # thread delete is never attempted (a real dead parent channel takes
        # its threads with it on Discord's side).
        assert deleted == 1
        new_channel.partial_message.delete.assert_awaited_once()
        new_channel.thread.delete.assert_awaited_once()
        old_channel.thread.delete.assert_not_awaited()

    async def test_a_failed_message_delete_does_not_stop_the_others(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store)
        first = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, first, BEFORE_START)
        second = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, second, BEFORE_START)
        channel.partial_message.delete = AsyncMock(
            side_effect=forbidden_error(50001)
        )
        occurrences = store.get_event_occurrences(event.event_id)

        deleted = await delete_event_posts(bot, event, occurrences)

        # Both message deletes were attempted even though they fail, and a
        # failed message delete does not stop the thread delete either.
        assert deleted == 0
        assert channel.partial_message.delete.await_count == 2
        assert channel.thread.delete.await_count == 2

    async def test_a_failed_thread_delete_does_not_stop_the_others(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        old_channel.thread.delete = AsyncMock(side_effect=forbidden_error(50001))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread

        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        old = store.create_occurrence(event.event_id, START)
        await post_occurrence(bot, event, old, BEFORE_START)
        store.set_occurrence_status(old.occurrence_id, EventStatus.OVER)
        moved = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=new_channel.id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        new_start = START + timedelta(days=1)
        new = store.create_occurrence(moved.event_id, new_start)
        await post_occurrence(bot, moved, new, new_start - timedelta(hours=1))
        occurrences = store.get_event_occurrences(moved.event_id)

        deleted = await delete_event_posts(bot, moved, occurrences)

        # The old thread's delete fails, but the message deletes (both posts)
        # still go through and the new thread is still removed.
        assert deleted == 2
        old_channel.thread.delete.assert_awaited_once()
        new_channel.thread.delete.assert_awaited_once()

    async def test_a_thread_already_gone_is_skipped_without_error(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, occurrence, BEFORE_START)
        channel.thread.delete = AsyncMock(side_effect=not_found_error())
        occurrences = store.get_event_occurrences(event.event_id)

        deleted = await delete_event_posts(bot, event, occurrences)

        # A thread already gone (deleted by a moderator, or by Discord along
        # with its parent channel) is not a failure worth logging as an error.
        assert deleted == 1
        channel.thread.delete.assert_awaited_once()


class TestSeriesEnd:
    # START is 20:00 UTC and the fake bot reads times in UTC, so a date-only
    # end typed for the day after START lands on this instant.
    END_OF_NEXT_DAY = datetime(2027, 1, 31, 23, 59, tzinfo=UTC)
    AFTER_FIRST_RUN = START + timedelta(minutes=90)

    async def make_series(
        self,
        bot: Any,
        store: EventStore,
        repeat_until: datetime | None,
    ) -> Any:
        event = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_until=repeat_until,
        )
        occurrence = store.create_occurrence(event.event_id, START)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        return event, posted

    async def test_the_run_on_the_end_day_still_happens(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(
            bot,
            store,
            self.END_OF_NEXT_DAY,
        )

        await refresh_occurrence_message(
            bot,
            event,
            posted,
            self.AFTER_FIRST_RUN,
        )

        starts = [
            occurrence.start_time
            for occurrence in store.get_event_occurrences(event.event_id)
        ]
        assert starts == [START, START + timedelta(days=1)]

    async def test_a_run_starting_exactly_at_the_end_still_happens(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(
            bot,
            store,
            START + timedelta(days=1),
        )

        seeded = ensure_next_recurring_occurrence(
            bot,
            event,
            posted,
            self.AFTER_FIRST_RUN,
        )

        assert seeded is not None
        assert seeded.start_time == START + timedelta(days=1)

    async def test_nothing_is_seeded_past_the_end(
        self,
        bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="gw2bot")
        event, posted = await self.make_series(
            bot,
            store,
            START + timedelta(days=1) - timedelta(minutes=1),
        )

        status = await refresh_occurrence_message(
            bot,
            event,
            posted,
            self.AFTER_FIRST_RUN,
        )

        assert status is EventStatus.OVER
        assert [
            occurrence.occurrence_id
            for occurrence in store.get_event_occurrences(event.event_id)
        ] == [posted.occurrence_id]
        assert "Recurring series has reached its end" in caplog.text
        assert event.title not in caplog.text

    async def test_a_catch_up_past_the_end_seeds_nothing(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # The bot was down across the last two runs inside the end. Skipping
        # them must not land on a run past it.
        event, posted = await self.make_series(
            bot,
            store,
            START + timedelta(days=2),
        )

        seeded = ensure_next_recurring_occurrence(
            bot,
            event,
            posted,
            START + timedelta(days=5),
        )

        assert seeded is None
        assert len(store.get_event_occurrences(event.event_id)) == 1

    async def test_a_catch_up_keeps_a_last_run_still_in_progress(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(
            bot,
            store,
            START + timedelta(days=2),
        )

        seeded = ensure_next_recurring_occurrence(
            bot,
            event,
            posted,
            START + timedelta(days=2, minutes=10),
        )

        assert seeded is not None
        assert seeded.start_time == START + timedelta(days=2)

    async def test_the_last_run_inside_the_end_is_recognised(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(
            bot,
            store,
            START + timedelta(hours=1),
        )

        assert is_last_run_of_series(bot, event, posted)

    async def test_a_run_with_another_inside_the_end_is_not_the_last(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(
            bot,
            store,
            self.END_OF_NEXT_DAY,
        )

        assert not is_last_run_of_series(bot, event, posted)

    async def test_a_series_without_an_end_has_no_last_run(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(bot, store, None)

        assert not is_last_run_of_series(bot, event, posted)

    async def test_a_one_off_event_is_not_a_series_last_run(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await post_new_event(bot, store)

        assert not is_last_run_of_series(bot, event, posted)

    async def test_a_run_already_seeded_past_a_new_end_still_counts(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # An edit pulled the end in after the next run was seeded. That run is
        # still in the store, so the one before it is not the series' last.
        event, posted = await self.make_series(
            bot,
            store,
            START + timedelta(hours=1),
        )
        store.create_occurrence(event.event_id, START + timedelta(days=1))

        assert not is_last_run_of_series(bot, event, posted)


class TestPruneSupersededOccurrences:
    async def make_series(
        self,
        bot: Any,
        store: EventStore,
        *,
        delete_previous_on_repeat: bool = True,
    ) -> Any:
        event = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            delete_previous_on_repeat=delete_previous_on_repeat,
        )
        old = store.create_occurrence(event.event_id, START)
        posted_old = await post_occurrence(bot, event, old, BEFORE_START)
        new_start = START + timedelta(days=1)
        new = store.create_occurrence(event.event_id, new_start)
        posted_new = await post_occurrence(
            bot, event, new, new_start - timedelta(hours=1)
        )
        return event, posted_old, posted_new

    async def test_removes_earlier_over_occurrences_and_their_posts(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted_old, posted_new = await self.make_series(bot, store)
        store.set_occurrence_status(
            posted_old.occurrence_id, EventStatus.OVER
        )

        deleted = await prune_superseded_occurrences(bot, event)

        assert deleted == 1
        assert store.get_occurrence(posted_old.occurrence_id) is None
        assert store.get_occurrence(posted_new.occurrence_id) is not None
        channel.partial_message.delete.assert_awaited()

    async def test_keeps_earlier_occurrence_that_is_not_over(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted_old, _ = await self.make_series(bot, store)

        deleted = await prune_superseded_occurrences(bot, event)

        # The still-live earlier occurrence must never be removed.
        assert deleted == 0
        assert store.get_occurrence(posted_old.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()

    async def test_no_op_for_an_event_that_did_not_opt_in(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted_old, _ = await self.make_series(
            bot, store, delete_previous_on_repeat=False
        )
        store.set_occurrence_status(
            posted_old.occurrence_id, EventStatus.OVER
        )

        deleted = await prune_superseded_occurrences(bot, event)

        # The opt-in is enforced inside the prune, so no caller can forget it.
        assert deleted == 0
        assert store.get_occurrence(posted_old.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()

    async def test_keeps_the_previous_post_until_the_next_one_is_live(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            delete_previous_on_repeat=True,
        )
        old = store.create_occurrence(event.event_id, START)
        posted_old = await post_occurrence(bot, event, old, BEFORE_START)
        store.set_occurrence_status(
            posted_old.occurrence_id, EventStatus.OVER
        )
        # The next occurrence is seeded but not posted yet.
        store.create_occurrence(event.event_id, START + timedelta(days=1))

        deleted = await prune_superseded_occurrences(bot, event)

        # Removing the old post before the new one is live would leave the
        # channel with no post at all.
        assert deleted == 0
        assert store.get_occurrence(posted_old.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()


class TestCancelOccurrence:
    async def make_series(
        self,
        bot: Any,
        store: EventStore,
        *,
        delete_previous_on_repeat: bool = True,
    ) -> Any:
        event = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            delete_previous_on_repeat=delete_previous_on_repeat,
        )
        occurrence = store.create_occurrence(event.event_id, START)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        return event, posted

    async def test_removes_the_occurrence_and_posts_the_next_one(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        assert store.get_occurrence(posted.occurrence_id) is None
        channel.partial_message.delete.assert_awaited_once()
        channel.thread.delete.assert_awaited_once()
        successor = cancellation.successor
        assert successor is not None
        assert successor.start_time == START + timedelta(days=1)
        # The cancelled post was the series' only posted occurrence, so the
        # scheduler would never pick the successor up: it has to be posted here
        # or the series would stay invisible forever.
        assert cancellation.successor_posted
        assert successor.message_id is not None
        assert len(channel.sent) == 2

    async def test_removes_the_cancelled_occurrences_signups(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        store.add_signup(
            occurrence_id=posted.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        assert store.get_signups(posted.occurrence_id) == []
        successor = cancellation.successor
        assert successor is not None
        # The roster belonged to the cancelled run; the next one starts empty
        # unless a member asked to be signed up automatically.
        assert store.get_signups(successor.occurrence_id) == []

    async def test_seeds_the_next_occurrence_with_auto_signups(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        successor = cancellation.successor
        assert successor is not None
        assert [
            signup.discord_user_id
            for signup in store.get_signups(successor.occurrence_id)
        ] == [11]

    async def test_reuses_a_successor_that_already_exists(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        # The scheduler already seeded the next run (the cancelled occurrence
        # is one it has moved past), so cancelling must not seed a second one.
        existing = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        successor = cancellation.successor
        assert successor is not None
        assert successor.occurrence_id == existing.occurrence_id
        assert len(store.get_event_occurrences(event.event_id)) == 1

    async def test_keeps_a_successor_that_is_already_posted(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        following = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )
        await post_occurrence(bot, event, following, BEFORE_START)

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        # The successor's post is already live, so it is left alone rather than
        # sent a second time.
        assert cancellation.successor_posted
        assert len(channel.sent) == 2

    async def test_subscribes_auto_signed_members_to_the_new_post(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        await cancel_occurrence(bot, event, posted, BEFORE_START)

        # A member carried onto the successor never touched its post, so
        # nothing else would subscribe them to it.
        channel.thread.add_user.assert_awaited_once()

    async def test_a_half_seeded_successor_is_taken_back(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        store.add_signup = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )

        with pytest.raises(SQLAlchemyError):
            await cancel_occurrence(bot, event, posted, BEFORE_START)

        # The successor's row commits before its roster is seeded, so a
        # failure part-way leaves a run the caller never saw returned and
        # cannot take back itself. Seeding has to land whole or not at all,
        # or the next maintenance pass posts that run while the one that
        # failed to cancel is still live.
        assert [
            occurrence.occurrence_id
            for occurrence in store.get_event_occurrences(event.event_id)
        ] == [posted.occurrence_id]

    async def test_skips_a_run_that_ended_without_being_retired(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        # An earlier run that ended while its refresh was failing: the clock
        # has passed it, but no maintenance pass has persisted OVER yet.
        stale = store.create_occurrence(
            event.event_id,
            START - timedelta(hours=3),
        )
        store.set_occurrence_message(stale.occurrence_id, 1234, 501, 777)
        target = store.create_occurrence(
            event.event_id,
            START + timedelta(hours=1),
        )
        posted = await post_occurrence(bot, event, target, START)

        cancellation = await cancel_occurrence(bot, event, posted, START)

        # The stale row still reads as live and still has a message, so taking
        # it for the series' next run would report a date already behind us
        # and leave the seeded run unposted.
        successor = cancellation.successor
        assert successor is not None
        assert successor.start_time == START + timedelta(days=1, hours=1)
        assert cancellation.successor_posted

    async def test_a_successor_removed_mid_post_is_reported_as_settled(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        plain_send = channel.send

        async def remove_the_successor_mid_send(**kwargs: Any) -> Any:
            message = await plain_send(**kwargs)
            # Another cancellation (or a delete) takes the successor while its
            # message is in flight, so persisting that message raises.
            pending = store.get_unposted_occurrences()
            if pending:
                store.delete_occurrence(pending[0].occurrence_id)
            return message

        channel.send = remove_the_successor_mid_send  # type: ignore

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        # The cancellation itself is done, so it reports the series as it
        # stands instead of raising a failure the commander would retry.
        assert store.get_occurrence(posted.occurrence_id) is None
        assert cancellation.successor is None
        assert not cancellation.successor_posted

    async def test_reports_the_run_another_cancellation_left_behind(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        successor = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )

        async def cancel_the_successor_too(*args: Any, **kwargs: Any) -> None:
            # Another commander cancels the successor while this cancellation
            # is clearing the first run's post, seeding and posting the run
            # after it in its place.
            store.delete_occurrence(successor.occurrence_id)
            following = store.create_occurrence(
                event.event_id,
                START + timedelta(days=2),
            )
            await posting.post_occurrence(bot, event, following, BEFORE_START)

        channel.thread.delete = AsyncMock(side_effect=cancel_the_successor_too)

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        # The run this cancellation seeded is gone, but the series is not: it
        # has to name the run that is actually there, or the commander is told
        # to rebuild an event that is still going.
        assert cancellation.successor is not None
        assert cancellation.successor.start_time == START + timedelta(days=2)
        assert cancellation.successor_posted

    async def test_reports_a_series_left_with_nothing(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        successor = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )

        async def take_the_successor_away(*args: Any, **kwargs: Any) -> None:
            store.delete_occurrence(successor.occurrence_id)

        channel.thread.delete = AsyncMock(side_effect=take_the_successor_away)

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        # Nothing was seeded in its place, so the series really has no next
        # run and saying so is the honest answer.
        assert cancellation.successor is None
        assert not cancellation.successor_posted

    async def test_a_posted_successor_survives_a_failed_roster_lookup(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        successor = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )
        real_get_signups = store.get_signups

        def fail_once_the_post_is_recorded(occurrence_id: int) -> Any:
            stored = store.get_occurrence(occurrence_id)
            if (
                occurrence_id == successor.occurrence_id
                and stored is not None
                and stored.message_id is not None
            ):
                raise SQLAlchemyError("boom")
            return real_get_signups(occurrence_id)

        store.get_signups = (  # type: ignore[method-assign]
            MagicMock(side_effect=fail_once_the_post_is_recorded)
        )

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        # Subscribing the roster follows delivery. Reporting the post as
        # undelivered would promise a retry the scheduler cannot make, since
        # it only posts rows that have no message.
        assert cancellation.successor_posted
        stored = store.get_occurrence(successor.occurrence_id)
        assert stored is not None
        assert stored.message_id is not None

    async def test_a_posted_successor_survives_failed_flag_cleanup(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        real_flag = store.set_occurrence_needs_refresh

        def fail_only_when_clearing(
            occurrence_id: int,
            needs_refresh: bool,
        ) -> None:
            if not needs_refresh:
                raise SQLAlchemyError("boom")
            real_flag(occurrence_id, needs_refresh)

        store.set_occurrence_needs_refresh = (  # type: ignore[method-assign]
            MagicMock(side_effect=fail_only_when_clearing)
        )

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        # Clearing the claim is housekeeping after a delivered post. Failing
        # the cancellation over it would report a live post as undelivered,
        # and the commander would be told to cancel again - calling off the
        # run now sitting in the channel.
        successor = cancellation.successor
        assert successor is not None
        assert cancellation.successor_posted
        stored = store.get_occurrence(successor.occurrence_id)
        assert stored is not None
        assert stored.message_id is not None

    async def test_the_successor_is_claimed_before_anything_is_destroyed(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        successor = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )
        claimed_before_delete: list[bool] = []
        real_delete = store.delete_occurrence

        def record_the_claim(occurrence_id: int) -> None:
            stored = store.get_occurrence(successor.occurrence_id)
            claimed_before_delete.append(
                stored is not None and stored.needs_refresh
            )
            real_delete(occurrence_id)

        store.delete_occurrence = (  # type: ignore[method-assign]
            MagicMock(side_effect=record_the_claim)
        )

        await cancel_occurrence(bot, event, posted, BEFORE_START)

        # Everything from the delete onwards is what posts the successor, so
        # the claim that lets the maintenance pass recover has to be in place
        # before the first destructive step, not after it.
        assert claimed_before_delete == [True]

    async def test_a_claim_that_will_not_write_stops_the_cancellation(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        store.create_occurrence(event.event_id, START + timedelta(days=1))
        store.set_occurrence_needs_refresh = (  # type: ignore[method-assign]
            MagicMock(side_effect=SQLAlchemyError("boom"))
        )

        with pytest.raises(SQLAlchemyError):
            await cancel_occurrence(bot, event, posted, BEFORE_START)

        # A claim that cannot be written means the store is unhealthy, and
        # deleting rows against it risks a series with no posted run and
        # nothing coming to post one. Nothing is touched; a retry is cheap.
        assert store.get_occurrence(posted.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()

    async def test_a_failed_claim_discards_the_seeded_successor(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        store.set_occurrence_needs_refresh = (  # type: ignore[method-assign]
            MagicMock(side_effect=SQLAlchemyError("boom"))
        )

        with pytest.raises(SQLAlchemyError):
            await cancel_occurrence(bot, event, posted, BEFORE_START)

        # The run this cancellation seeded is committed before the claim is
        # attempted. Left behind with the original still posted, the next
        # maintenance pass would publish it even though the cancellation was
        # reported as failed.
        assert [
            occurrence.occurrence_id
            for occurrence in store.get_event_occurrences(event.event_id)
        ] == [posted.occurrence_id]
        channel.partial_message.delete.assert_not_awaited()

    async def test_a_failed_delete_gives_back_the_claim(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        successor = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )
        store.delete_occurrence = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )

        with pytest.raises(SQLAlchemyError):
            await cancel_occurrence(bot, event, posted, BEFORE_START)

        # The cancellation did not happen, so the run it claimed is a future
        # one again: left claimed, the maintenance pass would post it while
        # the run that failed to cancel is still live.
        stored = store.get_occurrence(successor.occurrence_id)
        assert stored is not None
        assert not stored.needs_refresh

    async def test_an_interrupted_cancellation_leaves_the_successor_postable(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        channel.partial_message.delete = AsyncMock(
            side_effect=RuntimeError("the process went away")
        )

        with pytest.raises(RuntimeError):
            await cancel_occurrence(bot, event, posted, BEFORE_START)

        # Everything after the cancelled row is removed is what would have
        # posted the successor, and a restart anywhere in there would leave a
        # series with nothing posted - the one state the maintenance pass
        # leaves alone. The claim is what lets it recover.
        successor = store.get_event_occurrences(event.event_id)[0]
        assert successor.message_id is None
        assert successor.needs_refresh

    async def test_reports_a_successor_that_could_not_be_posted(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        channel.send_error = forbidden_error(50013)

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        # The cancellation itself already stands, so the failure is reported
        # rather than raised.
        assert store.get_occurrence(posted.occurrence_id) is None
        successor = cancellation.successor
        assert successor is not None
        assert not cancellation.successor_posted
        stored = store.get_occurrence(successor.occurrence_id)
        assert stored is not None
        # The series has no posted occurrence left, which is what normally
        # makes the scheduler leave a pending one alone; the flag is what lets
        # it retry this posting instead of hiding the series for good.
        assert stored.needs_refresh

    async def test_a_departed_auto_signup_does_not_cost_the_retry_claim(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        # The successor is seeded with that member, who has since left.
        bot.guild = FakeGuild({})
        channel.send_error = forbidden_error(50013)

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        assert not cancellation.successor_posted
        assert cancellation.retry_pending
        successor = cancellation.successor
        assert successor is not None
        stored = store.get_occurrence(successor.occurrence_id)
        assert stored is not None
        # The refresh flag is this cancellation's claim on the run, and it is
        # what the flag re-claim after a failed post reads back from its own
        # stale copy. A membership check ahead of the post would clear it -
        # the removal it makes refreshes an occurrence with no message - and
        # the series would be left with nothing posted and nothing coming.
        assert stored.needs_refresh

    async def test_a_successor_retired_by_its_check_is_not_reported_posted(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        # The successor is seeded with that member, who has since left - and
        # its own post is deleted while the check is asking, so taking them
        # off refreshes a message that is gone. The NotFound retires the
        # successor and seeds one behind it.
        bot.guild = FakeGuild({})
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        retired = cancellation.successor
        assert retired is not None
        # The run the series is on is the one the retirement seeded, not the
        # row that was posted and replaced seconds later. Reporting that one
        # sends the commander to an occurrence that is already history.
        assert retired.status is not EventStatus.OVER
        assert retired.occurrence_id != posted.occurrence_id

    async def test_a_store_failure_leaves_the_occurrence_in_place(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        real_delete = store.delete_occurrence

        def delete_all_but_the_cancelled_row(occurrence_id: int) -> None:
            if occurrence_id == posted.occurrence_id:
                raise SQLAlchemyError("boom")
            real_delete(occurrence_id)

        store.delete_occurrence = MagicMock(  # type: ignore[method-assign]
            side_effect=delete_all_but_the_cancelled_row
        )

        with pytest.raises(SQLAlchemyError):
            await cancel_occurrence(bot, event, posted, BEFORE_START)

        # Nothing public is touched before the row is gone, so the run is still
        # posted and the commander can try again.
        channel.partial_message.delete.assert_not_awaited()
        channel.thread.delete.assert_not_awaited()
        # The successor was committed in its own transaction before the delete
        # failed. Left behind, a maintenance pass would post next week's run
        # while this week's - which was never cancelled - is still live.
        assert [
            occurrence.occurrence_id
            for occurrence in store.get_event_occurrences(event.event_id)
        ] == [posted.occurrence_id]

    async def test_a_racing_post_is_not_sent_twice(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.DAILY)
        pending = store.create_occurrence(event.event_id, START)

        # The maintenance pass and a cancellation both post pending
        # occurrences, and each awaits Discord while the other can run.
        results = await asyncio.gather(
            post_pending_occurrence(bot, event, pending, BEFORE_START),
            post_pending_occurrence(bot, event, pending, BEFORE_START),
        )

        assert len(channel.sent) == 1
        assert sum(result is not None for result in results) == 1

    async def test_posting_one_event_does_not_block_another(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        other_channel = FakeChannel(channel_id=4321, thread=FakeThread(888))
        bot._channels[other_channel.id] = other_channel
        bot._channels[other_channel.thread.id] = other_channel.thread
        slow_event = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        quick_event = create_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
            channel_id=other_channel.id,
        )
        slow = store.create_occurrence(slow_event.event_id, START)
        quick = store.create_occurrence(quick_event.event_id, START)
        quick_posted = asyncio.Event()
        plain_send = channel.send

        async def wait_for_the_other_post(**kwargs: Any) -> Any:
            # The first send sits in what a Discord rate limit would feel
            # like, and only finishes once the unrelated event has posted.
            await quick_posted.wait()
            return await plain_send(**kwargs)

        channel.send = wait_for_the_other_post  # type: ignore

        async def post_the_quick_one() -> Any:
            try:
                return await post_pending_occurrence(
                    bot, quick_event, quick, BEFORE_START
                )
            finally:
                quick_posted.set()

        results = await asyncio.wait_for(
            asyncio.gather(
                post_pending_occurrence(
                    bot, slow_event, slow, BEFORE_START
                ),
                post_the_quick_one(),
            ),
            timeout=5,
        )

        # A shared lock would deadlock this: the stalled send would hold it
        # while the unrelated post waited for it. Posting is per occurrence,
        # so one event's delivery never holds up anyone else's.
        assert all(result is not None for result in results)

    async def test_a_successor_posted_by_the_scheduler_is_left_alone(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, posted = await self.make_series(bot, store)
        successor = store.create_occurrence(
            event.event_id,
            START + timedelta(days=1),
        )
        async def post_from_the_scheduler(*args: Any, **kwargs: Any) -> None:
            # Stand in for a maintenance pass that posts the successor while
            # the cancellation is clearing the cancelled run's post.
            await posting.post_occurrence(bot, event, successor, BEFORE_START)

        channel.thread.delete = AsyncMock(side_effect=post_from_the_scheduler)

        cancellation = await cancel_occurrence(
            bot, event, posted, BEFORE_START
        )

        # One post for the successor, and the cancellation reports the series
        # as posted rather than as a failure.
        assert len(channel.sent) == 2
        assert cancellation.successor_posted
        assert cancellation.successor is not None
        assert (
            cancellation.successor.occurrence_id == successor.occurrence_id
        )

    async def test_cancellation_logs_never_contain_user_content(
        self,
        bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        title = "SECRET EVENT TITLE"
        description = "SECRET EVENT DESCRIPTION"
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title=title,
            description=description,
            channel_id=1234,
            leader_discord_id=42,
            start_time=START,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, START)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)

        with caplog.at_level("DEBUG"):
            await cancel_occurrence(bot, event, posted, BEFORE_START)

        assert title not in caplog.text
        assert description not in caplog.text


class TestPostingLoggingSafety:
    async def test_posting_and_signup_logs_never_contain_user_content(
        self,
        bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        title = "SECRET EVENT TITLE"
        description = "SECRET EVENT DESCRIPTION"
        with caplog.at_level("DEBUG"):
            event = store.create_event(
                category=EventCategory.FRACTAL,
                title=title,
                description=description,
                channel_id=1234,
                leader_discord_id=42,
                start_time=START,
                duration_minutes=90,
                repeat_frequency=RepeatFrequency.NONE,
                repeat_days=(),
            )
            occurrence = store.create_occurrence(
                event.event_id,
                event.start_time,
            )
            occurrence = await post_occurrence(
                bot,
                event,
                occurrence,
                BEFORE_START,
            )
            await complete_signup(
                bot,
                event,
                occurrence,
                11,
                EventRole.DPS,
                (),
            )
            await remove_signup(bot, event, occurrence, 11)
            occurrences = store.get_event_occurrences(event.event_id)
            # The split decides what a deletion keeps and logs its counts, so
            # it runs here too rather than only under the delete below.
            split_event_history(event, occurrences, START + timedelta(days=1))
            await delete_event_posts(bot, event, occurrences)

        assert title not in caplog.text
        assert description not in caplog.text

    async def test_forum_post_logs_never_contain_user_content(
        self,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Posting into an existing forum post takes its own code path - reopen,
        # send, edit, keep the post - so it gets its own proof that no event
        # content reaches the logs, including when the send is refused.
        title = "SECRET EVENT TITLE"
        description = "SECRET EVENT DESCRIPTION"
        post = FakeForumPost(archived=True)
        bot = forum_post_bot(store, post)
        with caplog.at_level("DEBUG"):
            event = store.create_event(
                category=EventCategory.FRACTAL,
                title=title,
                description=description,
                channel_id=post.id,
                leader_discord_id=42,
                start_time=START,
                duration_minutes=90,
                repeat_frequency=RepeatFrequency.NONE,
                repeat_days=(),
            )
            occurrence = store.create_occurrence(
                event.event_id,
                event.start_time,
            )
            posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
            await complete_signup(bot, event, posted, 11, EventRole.DPS, ())
            await refresh_occurrence_message(
                bot,
                event,
                posted,
                START + timedelta(hours=3),
            )
            await delete_event_posts(bot, event, [posted])
            post.send_error = forbidden_error(50013)
            retry = store.create_occurrence(
                event.event_id,
                START + timedelta(days=1),
            )
            with pytest.raises(discord.HTTPException):
                await post_occurrence(bot, event, retry, BEFORE_START)

        assert title not in caplog.text
        assert description not in caplog.text

    async def test_membership_check_logs_never_contain_member_names(
        self,
        bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Checking the roster against the server resolves display names on the
        # way - the guild nickname of a member who is still there, the global
        # name of one who has gone - and those belong to the members, so
        # nothing along the check may write one out.
        title = "SECRET EVENT TITLE"
        description = "SECRET EVENT DESCRIPTION"
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title=title,
            description=description,
            channel_id=1234,
            leader_discord_id=42,
            start_time=START,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        await complete_signup(bot, event, posted, 11, EventRole.DPS, ())
        bot.users[11] = FakeUser(11, "SECRET DEPARTED NAME")
        bot.guild = FakeGuild({12: "SECRET MEMBER NAME"})

        with caplog.at_level("DEBUG"):
            await complete_signup(bot, event, posted, 12, EventRole.DPS, ())

        assert store.get_signup(posted.occurrence_id, 11) is None
        assert "SECRET DEPARTED NAME" not in caplog.text
        assert "SECRET MEMBER NAME" not in caplog.text
        assert title not in caplog.text
        assert description not in caplog.text

    async def test_reshuffle_and_notification_logs_never_contain_content(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        title = "SECRET EVENT TITLE"
        description = "SECRET EVENT DESCRIPTION"
        with caplog.at_level("DEBUG"):
            event = store.create_event(
                category=EventCategory.FRACTAL,
                title=title,
                description=description,
                channel_id=1234,
                leader_discord_id=42,
                start_time=START,
                duration_minutes=90,
                repeat_frequency=RepeatFrequency.NONE,
                repeat_days=(),
            )
            occurrence = store.create_occurrence(
                event.event_id,
                event.start_time,
            )
            occurrence = await post_occurrence(
                bot,
                event,
                occurrence,
                BEFORE_START,
            )
            await complete_signup(
                bot,
                event,
                occurrence,
                11,
                EventRole.QUICKNESS_DPS,
                (EventRole.DPS,),
            )
            # Reshuffles the flexer and sends the ping.
            await complete_signup(
                bot,
                event,
                occurrence,
                12,
                EventRole.QUICKNESS_DPS,
                (),
            )
            # Snap-back with a failing ping still logs only counts and types.
            channel.thread.send = AsyncMock(
                side_effect=forbidden_error(50001)
            )
            await remove_signup(bot, event, occurrence, 12)

        assert title not in caplog.text
        assert description not in caplog.text
        # The decisions stay traceable end to end without user content.
        assert "Resolved signup seating" in caplog.text
        assert "Resettled event roster" in caplog.text
        assert "Sent roster update notification" in caplog.text
        assert "Could not send roster update notification" in caplog.text

    async def test_thread_cleanup_is_traceable_end_to_end(
        self,
        bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        occurrences = store.get_event_occurrences(event.event_id)

        with caplog.at_level("DEBUG", logger="gw2bot.events.posting"):
            await delete_event_posts(bot, event, occurrences)

        # A successful thread delete is an external Discord action, so it must
        # leave a trace rather than only being visible when it fails.
        assert (
            f"Deleted event thread; occurrence_id={posted.occurrence_id}"
            in caplog.text
        )

    async def test_an_occurrence_without_a_thread_logs_the_skip(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        channel.create_thread_error = forbidden_error(50001)
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        assert posted.thread_id is None
        occurrences = store.get_event_occurrences(event.event_id)

        with caplog.at_level("DEBUG", logger="gw2bot.events.posting"):
            await delete_event_posts(bot, event, occurrences)

        # The skip is recorded too, so a post that never got a thread is
        # distinguishable from one whose cleanup silently did nothing.
        assert (
            f"No event thread to delete; skipping; "
            f"occurrence_id={posted.occurrence_id}" in caplog.text
        )

    async def test_missing_manage_threads_logs_actionable_permission_diagnostics(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        channel.thread.delete = AsyncMock(side_effect=forbidden_error(50013))
        occurrences = store.get_event_occurrences(event.event_id)

        with caplog.at_level("ERROR", logger="gw2bot.events.posting"):
            await delete_event_posts(bot, event, occurrences)

        # Deleting a thread needs Manage Threads (README documents this for
        # /event channels); a deployment missing it must get a log that names
        # the permission, not just an opaque error type.
        assert (
            "Could not delete event thread; reason=missing_permissions "
            f"occurrence_id={posted.occurrence_id} "
            "required_permissions=manage_threads "
            "(type=Forbidden status=403 code=50013)" in caplog.text
        )


class TestSeatSignup:
    """The seating primitive complete_signup and the manual adder share."""

    async def test_it_reports_the_seats_the_newcomer_moved(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (EventRole.ALACRITY_HEAL,),
        )

        signup, update = await seat_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_DPS,
            (),
        )

        assert signup.assigned_role is EventRole.QUICKNESS_DPS
        # A fractal seats one quickness in total, so the healer takes their
        # alacrity flex role to make room.
        assert update.reassigned == (
            RoleChange(
                discord_user_id=11,
                old_role=EventRole.QUICKNESS_HEAL,
                new_role=EventRole.ALACRITY_HEAL,
            ),
        )

    async def test_notify_false_leaves_the_announcement_to_the_caller(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A leader adding several members at once merges the updates into one
        # announcement of their own, so each seating must stay quiet.
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot,
            event,
            occurrence,
            11,
            EventRole.QUICKNESS_HEAL,
            (EventRole.ALACRITY_HEAL,),
        )
        channel.thread.send.reset_mock()

        _, update = await seat_signup(
            bot,
            event,
            occurrence,
            12,
            EventRole.QUICKNESS_DPS,
            (),
            notify=False,
        )

        assert update.reassigned
        channel.thread.send.assert_not_awaited()
        # The roster itself is still applied and the public message refreshed.
        seated = store.get_signup(occurrence.occurrence_id, 12)
        assert seated is not None
        channel.partial_message.edit.assert_awaited()


class TestSetMenteeRequest:
    async def make_run(
        self,
        bot: Any,
        store: EventStore,
        repeat_frequency: RepeatFrequency = RepeatFrequency.NONE,
    ) -> Any:
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border skirmish",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=START,
            duration_minutes=90,
            repeat_frequency=repeat_frequency,
            repeat_days=(),
            mentee_enabled=True,
        )
        occurrence = store.create_occurrence(event.event_id, START)
        posted = await post_occurrence(bot, event, occurrence, BEFORE_START)
        for user_id in (11, 12):
            store.add_signup(
                occurrence_id=posted.occurrence_id,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=False,
            )
        return event, posted

    async def test_a_claim_is_settled_and_shown_on_the_post(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await self.make_run(bot, store)

        first = await set_mentee_request(
            bot, event, occurrence, 11, requested=True
        )
        second = await set_mentee_request(
            bot, event, occurrence, 12, requested=True
        )

        assert first.mentee is MenteeStatus.MENTEE
        assert second.mentee is MenteeStatus.WAITLISTED
        edit = channel.partial_message.edit.await_args
        assert edit is not None
        mentee = next(
            field
            for field in edit.kwargs["embed"].fields
            if field.name == "🎓 Mentee"
        )
        assert mentee.value == "<@11>\n└ ⌛️ <@12>"

    async def test_withdrawing_hands_the_slot_on(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.make_run(bot, store)
        await set_mentee_request(bot, event, occurrence, 11, requested=True)
        await set_mentee_request(bot, event, occurrence, 12, requested=True)

        withdrawn = await set_mentee_request(
            bot, event, occurrence, 11, requested=False
        )

        assert withdrawn.mentee is MenteeStatus.NONE
        # Still on the roster, only off the slot.
        assert store.get_signup(occurrence.occurrence_id, 11) is not None
        next_up = store.get_signup(occurrence.occurrence_id, 12)
        assert next_up is not None
        assert next_up.mentee is MenteeStatus.MENTEE

    async def test_a_finished_run_keeps_its_roster(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.make_run(bot, store)
        store.set_occurrence_status(occurrence.occurrence_id, EventStatus.OVER)

        with pytest.raises(ValueError, match="already ended"):
            await set_mentee_request(
                bot, event, occurrence, 11, requested=True
            )

        signup = store.get_signup(occurrence.occurrence_id, 11)
        assert signup is not None
        assert signup.mentee is MenteeStatus.NONE

    async def test_a_slot_turned_off_takes_no_new_claims_but_lets_one_go(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.make_run(bot, store)
        await set_mentee_request(bot, event, occurrence, 11, requested=True)
        # The commander turned the slot off while the question sat open.
        store.update_event(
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
            mentee_enabled=False,
        )

        with pytest.raises(ValueError, match="no longer looking"):
            await set_mentee_request(
                bot, event, occurrence, 12, requested=True
            )
        withdrawn = await set_mentee_request(
            bot, event, occurrence, 11, requested=False
        )

        assert withdrawn.mentee is MenteeStatus.NONE
        untouched = store.get_signup(occurrence.occurrence_id, 12)
        assert untouched is not None
        assert untouched.mentee is MenteeStatus.NONE

    async def test_a_member_made_leader_meanwhile_is_refused(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        # The question was asked of a member; by the time they answered, the
        # commander had handed them the lead.
        event, occurrence = await self.make_run(bot, store)
        store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=11,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
            mentee_enabled=True,
        )

        with pytest.raises(ValueError, match="leading this event"):
            await set_mentee_request(
                bot, event, occurrence, 11, requested=True
            )

        signup = store.get_signup(occurrence.occurrence_id, 11)
        assert signup is not None
        assert signup.mentee is MenteeStatus.NONE

    async def test_a_refused_refresh_leaves_the_post_flagged_for_a_retry(
        self,
        bot: Any,
        store: EventStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event, occurrence = await self.make_run(bot, store)
        monkeypatch.setattr(
            posting_messages,
            "refresh_occurrence_message",
            AsyncMock(side_effect=SQLAlchemyError("database is locked")),
        )

        signup = await set_mentee_request(
            bot, event, occurrence, 11, requested=True
        )

        # The claim stands, and the maintenance pass will re-render the post
        # that still shows the slot as it was.
        assert signup.mentee is MenteeStatus.MENTEE
        flagged = store.get_occurrence(occurrence.occurrence_id)
        assert flagged is not None
        assert flagged.needs_refresh

    async def test_a_member_off_the_roster_is_told_so(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.make_run(bot, store)

        with pytest.raises(ValueError, match="not signed up"):
            await set_mentee_request(
                bot, event, occurrence, 99, requested=True
            )

    async def test_a_refused_write_is_reported_as_a_retry(
        self,
        bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = await self.make_run(bot, store)
        store.set_signup_mentee = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("SECRET STORE DETAIL")
        )

        with caplog.at_level("DEBUG"):
            with pytest.raises(ValueError, match="Try again"):
                await set_mentee_request(
                    bot, event, occurrence, 11, requested=True
                )

        assert "SQLAlchemyError" in caplog.text
        assert "SECRET STORE DETAIL" not in caplog.text

    async def test_an_automatic_sign_up_never_carries_the_claim(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await self.make_run(
            bot,
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        await set_mentee_request(bot, event, occurrence, 11, requested=True)
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            None,
            (),
        )

        successor = posting.ensure_next_recurring_occurrence(
            bot,
            event,
            occurrence,
            START + timedelta(hours=2),
        )

        assert successor is not None
        seeded = store.get_signup(successor.occurrence_id, 11)
        assert seeded is not None
        # Seated on the next run, but never as its mentee: that is only ever
        # the member's own answer to the question.
        assert seeded.mentee is MenteeStatus.NONE
        assert seeded.mentee_requested_at is None


MENTEE_LINE = "moved up from the mentee waitlist and is now the 🎓 mentee"


class TestMenteePromotionAnnouncements:
    def make_event(
        self,
        store: EventStore,
        category: EventCategory = EventCategory.WVW,
        *,
        mentee_enabled: bool = True,
    ) -> Any:
        return store.create_event(
            category=category,
            title="Border skirmish",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=START,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
            mentee_enabled=mentee_enabled,
        )

    async def post(self, bot: Any, store: EventStore, event: Any) -> Any:
        occurrence = store.create_occurrence(event.event_id, START)
        return await post_occurrence(bot, event, occurrence, BEFORE_START)

    def seat(
        self,
        store: EventStore,
        occurrence: Any,
        user_id: int,
        *,
        role: EventRole | None = None,
        waitlisted: bool = False,
        minutes: int = 0,
    ) -> None:
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=user_id,
            role=role,
            assigned_role=None if waitlisted else role,
            flex_roles=(),
            waitlisted=waitlisted,
            now=BEFORE_START - timedelta(days=1, minutes=-minutes),
        )

    def claim(self, store: EventStore, occurrence: Any, *user_ids: int):
        for offset, user_id in enumerate(user_ids):
            store.set_signup_mentee(
                occurrence.occurrence_id,
                user_id,
                True,
                BEFORE_START - timedelta(hours=10, minutes=-offset),
            )

    def announced(self, channel: FakeChannel) -> str:
        return "\n".join(
            call.args[0] for call in channel.thread.send.await_args_list
        )

    async def test_giving_up_the_slot_announces_the_next_mentee(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = self.make_event(store)
        occurrence = await self.post(bot, store, event)
        self.seat(store, occurrence, 11)
        self.seat(store, occurrence, 12)
        self.claim(store, occurrence, 11, 12)

        await set_mentee_request(bot, event, occurrence, 11, requested=False)

        channel.thread.send.assert_awaited_once()
        assert self.announced(channel) == (
            f"🔀 **Roster update**\n└ <@12> {MENTEE_LINE}"
        )

    async def test_taking_an_open_slot_is_not_announced(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The member just answered the question, so they know already.
        event = self.make_event(store)
        occurrence = await self.post(bot, store, event)
        self.seat(store, occurrence, 11)

        await set_mentee_request(bot, event, occurrence, 11, requested=True)

        channel.thread.send.assert_not_awaited()

    async def test_signing_out_announces_the_next_mentee(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = self.make_event(store)
        occurrence = await self.post(bot, store, event)
        self.seat(store, occurrence, 11)
        self.seat(store, occurrence, 12)
        self.claim(store, occurrence, 11, 12)

        _, update = await remove_signup(bot, event, occurrence, 11)

        assert [
            signup.discord_user_id for signup in update.mentee_promoted
        ] == [12]
        assert f"<@12> {MENTEE_LINE}" in self.announced(channel)

    async def test_a_freed_seat_can_hand_on_the_slot_too(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # Member 16 asked while waiting for a seat, so the slot sat open.
        # Freeing a seat seats them, and the slot is theirs: one announcement
        # says both.
        event = self.make_event(store, EventCategory.STORY)
        occurrence = await self.post(bot, store, event)
        for minutes, user_id in enumerate(range(11, 16)):
            self.seat(store, occurrence, user_id, minutes=minutes)
        self.seat(store, occurrence, 16, waitlisted=True, minutes=10)
        self.claim(store, occurrence, 16)

        await remove_signup(bot, event, occurrence, 11)

        channel.thread.send.assert_awaited_once()
        announced = self.announced(channel)
        assert "<@16> moved up from the waitlist" in announced
        assert f"<@16> {MENTEE_LINE}" in announced

    async def test_an_edit_that_unseats_the_mentee_announces_the_next(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = self.make_event(store, EventCategory.FRACTAL)
        occurrence = await self.post(bot, store, event)
        self.seat(store, occurrence, 11, role=EventRole.DPS)
        self.seat(
            store,
            occurrence,
            12,
            role=EventRole.QUICKNESS_HEAL,
            minutes=1,
        )
        self.claim(store, occurrence, 11, 12)

        # The only healer seat is taken, so the new pick costs member 11
        # their seat - and with it the slot.
        result = await apply_signup_edit(
            bot,
            event,
            occurrence,
            11,
            EventRole.ALACRITY_HEAL,
            (),
            allow_waitlist=True,
        )

        assert result.signup is not None
        assert result.signup.waitlisted
        assert f"<@12> {MENTEE_LINE}" in self.announced(channel)

    async def test_a_category_change_that_unseats_the_mentee_reports_it(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event = self.make_event(store)
        occurrence = await self.post(bot, store, event)
        for minutes, user_id in enumerate(range(11, 17)):
            self.seat(store, occurrence, user_id, minutes=minutes)
        # The last to sign up holds the slot; a Story squad has no seat
        # for them.
        self.claim(store, occurrence, 16, 12)
        story = replace(event, category=EventCategory.STORY)

        _, update = rebalance_occurrence_roster(bot, story, occurrence)

        assert [
            signup.discord_user_id for signup in update.mentee_promoted
        ] == [12]

    async def test_a_slot_that_is_turned_off_moves_silently(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # Claims left from before the slot was turned off still move, but
        # the post no longer shows the slot, so nothing names it.
        event = self.make_event(store, mentee_enabled=False)
        occurrence = await self.post(bot, store, event)
        self.seat(store, occurrence, 11)
        self.seat(store, occurrence, 12)
        self.claim(store, occurrence, 11, 12)

        _, update = await remove_signup(bot, event, occurrence, 11)

        assert update.mentee_promoted == ()
        channel.thread.send.assert_not_awaited()
        moved = store.get_signup(occurrence.occurrence_id, 12)
        assert moved is not None
        assert moved.mentee is MenteeStatus.MENTEE

    def test_the_message_names_the_new_mentee(self) -> None:
        signup = EventSignup(
            occurrence_id=1,
            discord_user_id=12,
            role=None,
            assigned_role=None,
            flex_roles=(),
            signed_up_at=START,
            waitlisted=False,
            mentee=MenteeStatus.MENTEE,
        )

        assert roster_update_messages(
            RosterUpdate(mentee_promoted=(signup,))
        ) == [f"🔀 **Roster update**\n└ <@12> {MENTEE_LINE}"]

    def test_a_batch_names_only_the_final_mentee(self) -> None:
        def mentee(user_id: int) -> EventSignup:
            return EventSignup(
                occurrence_id=1,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                signed_up_at=START,
                waitlisted=False,
                mentee=MenteeStatus.MENTEE,
            )

        def merged(*user_ids: int, removed: tuple[int, ...] = ()) -> list[int]:
            return [
                signup.discord_user_id
                for signup in merge_roster_updates(
                    [
                        RosterUpdate(mentee_promoted=(mentee(user_id),))
                        for user_id in user_ids
                    ],
                    removed,
                ).mentee_promoted
            ]

        # One slot: a later promotion means the earlier one was undone.
        assert merged(12, 13) == [13]
        assert merged(12, 12) == [12]
        # The last holder left in the same batch, so nobody named here holds
        # it; whoever that removal handed it to comes in a later update.
        assert merged(12, 13, removed=(13,)) == []
        assert merge_roster_updates(
            [RosterUpdate(mentee_promoted=(mentee(12),))]
        ).has_changes


def make_fill(
    user_id: int,
    role: EventRole | None,
    assigned_role: EventRole | None = None,
    flex_roles: tuple[EventRole, ...] = (),
    waitlisted: bool = False,
    signed_up_at: datetime = START,
) -> EventSignup:
    return replace(
        make_signup(
            user_id,
            role,
            assigned_role,
            flex_roles,
            waitlisted,
            signed_up_at,
        ),
        fill=True,
    )


def seats(signups: Sequence[EventSignup] | None) -> dict[int, Any]:
    assert signups is not None
    return {
        signup.discord_user_id: (
            "waitlist" if signup.waitlisted else signup.assigned_role
        )
        for signup in signups
    }


class TestSettleRosterWithFills:
    def test_a_member_takes_the_seat_of_a_fill_with_nowhere_else_to_go(
        self,
    ) -> None:
        settled = settle_roster(
            FRACTAL_CAPACITY,
            [
                make_fill(1, EventRole.QUICKNESS_HEAL, EventRole.QUICKNESS_HEAL),
                make_signup(2, EventRole.QUICKNESS_HEAL, waitlisted=True),
            ],
        )

        assert seats(settled) == {1: "waitlist", 2: EventRole.QUICKNESS_HEAL}

    def test_a_fill_who_can_flex_moves_seat_instead(self) -> None:
        settled = settle_roster(
            FRACTAL_CAPACITY,
            [
                make_fill(
                    1,
                    EventRole.QUICKNESS_HEAL,
                    EventRole.QUICKNESS_HEAL,
                    (EventRole.ALACRITY_DPS,),
                ),
                make_signup(2, EventRole.QUICKNESS_HEAL, waitlisted=True),
            ],
        )

        assert seats(settled) == {
            1: EventRole.ALACRITY_DPS,
            2: EventRole.QUICKNESS_HEAL,
        }

    def test_a_fill_never_takes_a_seat_from_a_member(self) -> None:
        settled = settle_roster(
            FRACTAL_CAPACITY,
            [
                make_signup(1, EventRole.QUICKNESS_HEAL, EventRole.QUICKNESS_HEAL),
                make_fill(2, EventRole.QUICKNESS_HEAL, waitlisted=True),
            ],
        )

        assert seats(settled) == {1: EventRole.QUICKNESS_HEAL, 2: "waitlist"}

    def test_a_member_on_the_waitlist_goes_ahead_of_an_earlier_fill(
        self,
    ) -> None:
        settled = settle_roster(
            FRACTAL_CAPACITY,
            [
                make_fill(1, EventRole.QUICKNESS_HEAL, waitlisted=True),
                make_signup(
                    2,
                    EventRole.QUICKNESS_HEAL,
                    waitlisted=True,
                    signed_up_at=START + timedelta(minutes=1),
                ),
            ],
        )

        assert seats(settled) == {1: "waitlist", 2: EventRole.QUICKNESS_HEAL}

    def test_a_headcount_roster_moves_its_latest_fill_down(self) -> None:
        story = CATEGORY_CAPACITIES[EventCategory.STORY]
        fills = [
            make_fill(user_id, None, signed_up_at=START + timedelta(minutes=user_id))
            for user_id in range(1, 6)
        ]

        settled = settle_roster(
            story,
            [*fills, make_signup(9, None, waitlisted=True)],
        )

        assert seats(settled) == {
            1: None,
            2: None,
            3: None,
            4: None,
            5: "waitlist",
            9: None,
        }

    def test_a_category_change_seats_fills_after_everyone_else(self) -> None:
        reseated = rebalance_signups(
            FRACTAL_CAPACITY,
            [
                make_fill(1, EventRole.QUICKNESS_HEAL, EventRole.QUICKNESS_HEAL),
                make_signup(
                    2,
                    EventRole.QUICKNESS_HEAL,
                    waitlisted=True,
                    signed_up_at=START + timedelta(minutes=1),
                ),
            ],
        )

        assert seats(reseated)[2] is EventRole.QUICKNESS_HEAL
        # Widened with the DPS fallback a category change gives everyone.
        assert seats(reseated)[1] is EventRole.DPS


class TestFillSignups:
    async def test_a_member_signing_up_moves_a_fill_to_the_waitlist(
        self,
        bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        fill = await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, (), fill=True
        )
        assert fill.fill and not fill.waitlisted
        channel.thread.send.reset_mock()

        member = await complete_signup(
            bot, event, occurrence, 12, EventRole.QUICKNESS_HEAL, ()
        )

        assert member.assigned_role is EventRole.QUICKNESS_HEAL
        moved = store.get_signup(occurrence.occurrence_id, 11)
        assert moved is not None and moved.waitlisted and moved.fill
        sent = " ".join(
            str(call.args[0]) for call in channel.thread.send.await_args_list
        )
        assert "<@11> (fill) moved to the waitlist" in sent

    async def test_a_fill_signing_up_waits_behind_a_full_roster(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )

        fill = await complete_signup(
            bot, event, occurrence, 12, EventRole.QUICKNESS_HEAL, (), fill=True
        )

        assert fill.waitlisted
        kept = store.get_signup(occurrence.occurrence_id, 11)
        assert kept is not None and not kept.waitlisted

    async def test_becoming_a_fill_gives_the_seat_to_a_waiting_member(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        await complete_signup(
            bot, event, occurrence, 12, EventRole.QUICKNESS_HEAL, ()
        )

        changed = await change_signup_fill(
            bot, event, occurrence, 11, True, now=BEFORE_START
        )

        assert changed is not None and changed.fill and changed.waitlisted
        promoted = store.get_signup(occurrence.occurrence_id, 12)
        assert promoted is not None
        assert promoted.assigned_role is EventRole.QUICKNESS_HEAL

    async def test_stopping_being_a_fill_outranks_the_remaining_fills(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, (), fill=True
        )
        await complete_signup(
            bot, event, occurrence, 12, EventRole.QUICKNESS_HEAL, (), fill=True
        )

        changed = await change_signup_fill(
            bot, event, occurrence, 12, False, now=BEFORE_START
        )

        assert changed is not None and not changed.fill
        assert changed.assigned_role is EventRole.QUICKNESS_HEAL
        # Priority among everyone else counts from the change.
        assert changed.signed_up_at == BEFORE_START
        bumped = store.get_signup(occurrence.occurrence_id, 11)
        assert bumped is not None and bumped.waitlisted

    async def test_changing_fill_costs_an_edit(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(bot, store)
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        store.set_signup_edit_tokens(
            occurrence.occurrence_id, 11, 0.0, BEFORE_START
        )

        with pytest.raises(ValueError):
            await change_signup_fill(
                bot, event, occurrence, 11, True, now=BEFORE_START
            )
        unchanged = store.get_signup(occurrence.occurrence_id, 11)
        assert unchanged is not None and not unchanged.fill

    def test_a_roster_filled_out_by_fills_still_reads_open(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        roles = (
            EventRole.QUICKNESS_HEAL,
            EventRole.ALACRITY_DPS,
            EventRole.DPS,
            EventRole.DPS,
            EventRole.DPS,
        )
        members = [
            make_signup(user_id, role, role)
            for user_id, role in enumerate(roles, start=1)
        ]
        fills = [replace(signup, fill=True) for signup in members]

        assert (
            occurrence_status(event, occurrence, members, BEFORE_START)
            is EventStatus.FULL
        )
        assert (
            occurrence_status(event, occurrence, fills, BEFORE_START)
            is EventStatus.OPEN
        )

    async def test_every_run_carries_into_later_automatic_signups(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(5,),
        )
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )
        store.set_auto_signup(
            event.event_id,
            11,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_HEAL,
            (),
        )

        changed = await apply_fill_choice(
            bot, event, occurrence, 11, True, every_run=True, now=BEFORE_START
        )

        assert changed is not None and changed.fill
        assert store.get_fill_preference(event.event_id, 11)
        later = store.create_occurrence(
            event.event_id,
            event.start_time + timedelta(days=7),
        )
        apply_auto_signups(bot, event, later)
        seeded = store.get_signup(later.occurrence_id, 11)
        assert seeded is not None and seeded.fill

    async def test_only_this_run_leaves_the_series_alone(
        self,
        bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = await post_new_event(
            bot,
            store,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(5,),
        )
        await complete_signup(
            bot, event, occurrence, 11, EventRole.QUICKNESS_HEAL, ()
        )

        await apply_fill_choice(
            bot, event, occurrence, 11, True, every_run=False, now=BEFORE_START
        )

        assert not store.get_fill_preference(event.event_id, 11)

    def test_a_fill_moved_down_and_back_up_in_one_batch_is_no_move(
        self,
    ) -> None:
        signup = make_fill(11, EventRole.DPS, waitlisted=True)

        merged = merge_roster_updates(
            [
                RosterUpdate(demoted=(signup,)),
                RosterUpdate(promoted=(replace(signup, waitlisted=False),)),
            ]
        )

        assert not merged.has_changes

    def test_a_deleted_event_takes_its_fill_choices_with_it(
        self,
        store: EventStore,
    ) -> None:
        event = create_event(store, repeat_frequency=RepeatFrequency.WEEKLY)
        store.set_fill_preference(event.event_id, 11, True)

        store.delete_event(event.event_id)

        assert not store.get_fill_preference(event.event_id, 11)
