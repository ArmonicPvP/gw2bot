import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import discord
import pytest
from discord.utils import MISSING
from sqlalchemy.exc import SQLAlchemyError

from gw2bot.events.commands import EventCommands
from gw2bot.events.posting import (
    OccurrenceCancellation,
    cancel_occurrence,
    check_roster_membership,
    post_occurrence,
)
from gw2bot.config import DEFAULT_EVENT_CREATE_ROLE_ID as EVENT_CREATE_ROLE_ID
from gw2bot.events.formatting import (
    EVENT_SCHEDULE_HINT,
    format_event_datetime,
    next_occurrence_start,
)
from gw2bot.events.scheduler import run_event_maintenance
from gw2bot.events.models import (
    AutoSignupChoice,
    MAX_PING_ROLES,
    STATUS_COLORS,
    EventCategory,
    EventRole,
    EventStatus,
    MenteeStatus,
    PreferenceMode,
    RepeatFrequency,
)
from gw2bot.events.store import EventStore
from gw2bot.core.logging_setup import SecretRegistry, configure_logging
from gw2bot.events.views.roster import _departed_summary
from gw2bot.events.views.shared import _ping_role_options
from gw2bot.events.views.signup import (
    _describe_signup_settings,
    _signup_summary,
)
from gw2bot.events.views import (
    EVENT_CHANNEL_TYPES,
    PING_ROLE_OPTION_LIMIT,
    AutoSignupChoiceView,
    CategoryPickView,
    ChangeFieldSelect,
    ChangeFieldView,
    ChannelMoveConfirmView,
    ChannelPickSelect,
    ChannelPickView,
    DisableAutoSignupView,
    EditSignupFlow,
    EditWaitlistConfirmView,
    EventCancelConfirmView,
    EventConfirmView,
    EventDeleteConfirmView,
    EventDetailsConfirmView,
    EventDetailsModal,
    EventDraft,
    EventEditConfirmView,
    EventFieldEditModal,
    EventRestoreConfirmView,
    EventRosterEditView,
    EventRepeatModal,
    EventScheduleModal,
    EventSettingsButton,
    EventSignOutButton,
    EventSignUpButton,
    FlexRolesSelect,
    LeaderFlexRolesView,
    LeaderHandoverView,
    LeaderRolePickView,
    LeaderSignOutConfirmView,
    MenteeChoiceView,
    MenteeSlotPickView,
    ADD_SELECT_MAX_MEMBERS,
    AddSignupsRoleSelect,
    AddSignupsRoleView,
    AddSignupsSelect,
    AddSignupsView,
    PingRolesPickView,
    PingRolesSelect,
    RemoveSignupsSelect,
    RemoveSignupsView,
    RememberChoiceView,
    RepeatChoiceView,
    RetryFieldEditView,
    RolePickSelect,
    RolePickView,
    SignOutChoiceView,
    SignOutConfirmView,
    SignupFlow,
    SignupSettingsView,
    UpdateRememberedRolesView,
    build_event_preview,
    build_signup_view,
    draft_from_event,
    pingable_roles,
    send_event_preview,
    start_signup_flow,
)

from factories import (
    FakeGuild,
    default_config,
    forbidden_error,
    not_found_error,
)
from test_event_posting import (
    FakeBot,
    FakeChannel,
    FakeForumPost,
    FakeThread,
    FakeUser,
    forum_post_bot,
)

FUTURE_START_TEXT = "01.30.2107 20:00"
# A commander id distinctive enough to register as a secret and look
# for in console output without matching anything else in a log line.
EVENT_LOG_USER_ID = 987654321


def make_bot() -> Any:
    return cast(
        Any,
        SimpleNamespace(
            event_timezone=ZoneInfo("UTC"),
            event_store=None,
            _config=default_config(),
        ),
    )


def make_interaction(
    *,
    role_ids: tuple[int, ...] = (),
    message: Any = None,
    guild: Any = None,
) -> Any:
    interaction = MagicMock()
    interaction.user = SimpleNamespace(
        id=42,
        roles=[SimpleNamespace(id=role_id) for role_id in role_ids],
    )
    interaction.message = message
    # Explicitly None rather than a MagicMock: display-name resolution reads
    # the guild, and an auto-created mock would answer every member lookup.
    interaction.guild = guild
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    # Commands that cannot answer inside the three-second window defer and
    # follow up instead: /event edit checks the roster against the server
    # first, and /event remind sends the ping before it reports back.
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def ephemeral_message() -> Any:
    return SimpleNamespace(flags=SimpleNamespace(ephemeral=True))


def preview_kwargs(interaction: Any) -> Any:
    """The preview /event edit sent; it defers first, so it is a follow-up."""
    assert interaction.followup.send.await_args is not None
    return interaction.followup.send.await_args.kwargs


class TestEventCommandGroup:
    def test_registers_event_command_group(self) -> None:
        group = EventCommands(make_bot())
        commands = {command.name for command in group.commands}

        assert group.name == "event"
        assert group.guild_only
        assert commands == {
            "new",
            "edit",
            "remind",
            "cancel",
            "delete",
            "restore",
        }

    async def test_new_rejects_users_without_the_create_role(self) -> None:
        group = EventCommands(make_bot())
        interaction = make_interaction()

        await cast(Any, group.new.callback)(group, interaction)

        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        kwargs = interaction.response.send_message.await_args.kwargs
        assert kwargs["ephemeral"] is True
        interaction.response.send_modal.assert_not_awaited()

    async def test_new_opens_the_details_modal_for_authorized_users(
        self,
    ) -> None:
        group = EventCommands(make_bot())
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.new.callback)(group, interaction)

        interaction.response.send_modal.assert_awaited_once()
        assert interaction.response.send_modal.await_args is not None
        modal = interaction.response.send_modal.await_args.args[0]
        assert isinstance(modal, EventDetailsModal)

    async def test_new_builds_the_ping_picker_from_the_setting(self) -> None:
        group = EventCommands(ping_bot())
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            guild=ping_guild(),
        )

        await cast(Any, group.new.callback)(group, interaction)

        modal = interaction.response.send_modal.await_args.args[0]
        assert modal.ping_roles is not None
        assert option_values(modal.ping_roles) == ["10", "20", "30"]


class TestEventDraft:
    def test_incomplete_draft_reports_missing_fields(self) -> None:
        draft = EventDraft(leader_discord_id=42)

        assert not draft.is_complete()
        with pytest.raises(ValueError, match="missing required fields"):
            draft.to_event()

    def test_complete_draft_builds_an_event(self) -> None:
        draft = EventDraft(
            leader_discord_id=42,
            category=EventCategory.RAID,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(6,),
        )

        assert draft.is_complete()
        event = draft.to_event(event_id=9)
        assert event.event_id == 9
        assert event.category is EventCategory.RAID
        assert event.repeat_days == (6,)


def make_forum_post(post_id: int = 901, parent_id: int = 4321) -> Any:
    return SimpleNamespace(
        id=post_id,
        type=discord.ChannelType.public_thread,
        parent_id=parent_id,
    )


def make_channel_thread(thread_id: int = 902, parent_id: int = 1234) -> Any:
    return SimpleNamespace(
        id=thread_id,
        type=discord.ChannelType.public_thread,
        parent_id=parent_id,
    )


def make_destination_bot() -> Any:
    # A forum and a text channel, so a picked thread's parent decides whether it
    # is a forum post or a thread under a channel.
    channels = {
        4321: SimpleNamespace(id=4321, type=discord.ChannelType.forum),
        1234: SimpleNamespace(id=1234, type=discord.ChannelType.text),
    }
    return cast(
        Any,
        SimpleNamespace(
            event_timezone=ZoneInfo("UTC"),
            event_store=None,
            # The preview's footer reads the calendar off the config, so even
            # a bot that only answers destination questions carries one.
            _config=default_config(),
            get_channel=channels.get,
            fetch_channel=AsyncMock(side_effect=not_found_error()),
        ),
    )


class TestEventChannelChoices:
    """An event goes to a text channel or into a forum post that exists."""

    def test_details_modal_offers_channels_and_forum_posts(self) -> None:
        modal = EventDetailsModal(make_bot(), EventDraft(leader_discord_id=42))

        assert discord.ChannelType.text in modal.channel.channel_types
        # A forum post is a public thread; Discord's picker has no narrower type.
        assert discord.ChannelType.public_thread in modal.channel.channel_types

    def test_change_channel_picker_offers_the_same_choices(self) -> None:
        select = ChannelPickSelect()

        assert set(select.channel_types) == set(EVENT_CHANNEL_TYPES)

    def test_forum_and_private_thread_types_are_never_offered(self) -> None:
        # Posting to a forum channel would open a new post, and a private thread
        # is never a forum post; events go to a channel or an existing post.
        assert discord.ChannelType.forum not in EVENT_CHANNEL_TYPES
        assert discord.ChannelType.media not in EVENT_CHANNEL_TYPES
        assert discord.ChannelType.private_thread not in EVENT_CHANNEL_TYPES

    async def test_details_modal_accepts_a_forum_post(self) -> None:
        draft = EventDraft(leader_discord_id=42)
        modal = EventDetailsModal(make_destination_bot(), draft)
        modal.category._values = ["Raid"]
        modal.title_input._value = "Kitty Cleanup"
        modal.description_input._value = "Bring food."
        cast(Any, modal.channel)._values = [make_forum_post()]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.channel_id == 901
        kwargs = interaction.response.send_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventDetailsConfirmView)

    async def test_details_modal_rejects_a_thread_under_a_channel(self) -> None:
        draft = EventDraft(leader_discord_id=42)
        modal = EventDetailsModal(make_destination_bot(), draft)
        modal.category._values = ["Raid"]
        modal.title_input._value = "Kitty Cleanup"
        modal.description_input._value = "Bring food."
        cast(Any, modal.channel)._values = [make_channel_thread()]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        # Only forum posts are supported, and the retry keeps the rest of the
        # details so just the destination has to be picked again.
        assert draft.channel_id is None
        assert draft.title == "Kitty Cleanup"
        text = interaction.response.send_message.await_args.args[0]
        assert "forum post" in text
        assert "Try again" in text

    async def test_change_channel_picker_rejects_a_thread_under_a_channel(
        self,
    ) -> None:
        draft = EventDraft(leader_discord_id=42, channel_id=1234)
        view = ChannelPickView(make_destination_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await view.pick(interaction, make_channel_thread())

        assert draft.channel_id == 1234
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "forum post" in kwargs["content"]
        assert isinstance(kwargs["view"], ChannelPickView)

    async def test_change_channel_picker_accepts_a_forum_post(self) -> None:
        draft = EventDraft(
            leader_discord_id=42,
            category=EventCategory.RAID,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
        )
        view = ChannelPickView(make_destination_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await view.pick(interaction, make_forum_post())

        assert draft.channel_id == 901


class TestEventDetailsModal:
    async def test_submit_stores_details_and_previews_them(self) -> None:
        draft = EventDraft(leader_discord_id=42)
        modal = EventDetailsModal(make_bot(), draft)
        modal.category._values = ["Raid"]
        modal.title_input._value = "  Kitty Cleanup  "
        modal.description_input._value = "Bring food."
        cast(Any, modal.channel)._values = [SimpleNamespace(id=1234)]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.category is EventCategory.RAID
        assert draft.title == "Kitty Cleanup"
        assert draft.description == "Bring food."
        assert draft.channel_id == 1234
        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        kwargs = interaction.response.send_message.await_args.kwargs
        assert kwargs["ephemeral"] is True
        # The details are shown back as an event preview rather than as a
        # "press Continue" prompt, so what was entered can be checked first.
        preview, confirmation = kwargs["embeds"]
        assert "Kitty Cleanup" in cast(str, preview.title)
        assert preview.description == "Bring food."
        assert "<#1234>" in {field.value for field in preview.fields}
        assert "Next" in cast(str, confirmation.description)
        assert isinstance(kwargs["view"], EventDetailsConfirmView)


class FakeRole:
    def __init__(self, role_id: int, name: str):
        self.id = role_id
        self.name = name


class FakeRoleGuild:
    """A guild that answers the role lookups the ping picker makes."""

    def __init__(self, *roles: FakeRole):
        # Discord gives @everyone the server's own id.
        self.id = 1
        # @everyone is always in a real guild's role list, so it is always in
        # this one: the picker must never offer it.
        self.roles = [FakeRole(1, "@everyone"), *roles]

    def get_role(self, role_id: int) -> Any:
        return next(
            (role for role in self.roles if role.id == role_id),
            None,
        )


def ping_guild() -> Any:
    return cast(
        Any,
        FakeRoleGuild(
            FakeRole(20, "Raiders"),
            FakeRole(10, "Fractals"),
            FakeRole(30, "WvW"),
            FakeRole(40, "Officers"),
            # Named the way a role had to be named to be pingable before
            # officers listed them, and not listed: the name alone must never
            # make it pingable.
            FakeRole(50, "[GW2] Strikes"),
        ),
    )


# The roles /settings roles event_ping lists for ping_guild(), in the order an
# officer typed them.
PINGABLE_ROLE_IDS = (20, 10, 30)


def make_ping_bot(*role_ids: int) -> Any:
    bot = make_bot()
    bot._config = default_config(event_ping_role_ids=role_ids)
    return bot


def ping_bot() -> Any:
    return make_ping_bot(*PINGABLE_ROLE_IDS)


def values_of(options: list[discord.SelectOption]) -> list[str]:
    return [option.value for option in options]


def option_values(select: Any) -> list[str]:
    return values_of(select.options)


class TestPingRoleOptions:
    def test_only_listed_roles_are_offered_sorted_by_name(self) -> None:
        roles = pingable_roles(ping_guild(), PINGABLE_ROLE_IDS)

        # The officer role and "[GW2] Strikes" are not listed, so they are
        # out, and @everyone can never be reached from here.
        assert [role.id for role in roles] == [10, 20, 30]

    def test_a_name_never_makes_a_role_pingable(self) -> None:
        # The prefix that used to qualify a role counts for nothing now.
        assert 50 not in {
            role.id for role in pingable_roles(ping_guild(), PINGABLE_ROLE_IDS)
        }

    def test_a_listed_role_the_server_no_longer_has_is_left_out(self) -> None:
        roles = pingable_roles(ping_guild(), (10, 999))

        assert [role.id for role in roles] == [10]

    def test_no_guild_offers_nothing(self) -> None:
        assert pingable_roles(None, PINGABLE_ROLE_IDS) == []

    def test_the_drafts_roles_are_preselected(self) -> None:
        options = _ping_role_options(ping_bot(), ping_guild(), (20,))

        assert [option.default for option in options] == [False, True, False]

    def test_a_picked_role_taken_off_the_list_is_still_offered(self) -> None:
        # It was a valid choice when it was picked, so an edit about something
        # else must not quietly stop the event pinging it.
        options = _ping_role_options(ping_bot(), ping_guild(), (40,))

        assert values_of(options)[0] == "40"
        assert options[0].default is True

    def test_a_picked_role_that_no_longer_exists_is_dropped(self) -> None:
        # Discord would refuse the mention anyway.
        options = _ping_role_options(ping_bot(), ping_guild(), (999,))

        assert "999" not in values_of(options)

    def test_the_option_list_stays_within_what_discord_accepts(self) -> None:
        guild = cast(
            Any,
            FakeRoleGuild(
                *(
                    FakeRole(100 + index, f"Squad {index:03d}")
                    for index in range(40)
                )
            ),
        )
        # A full list, plus two roles the event still pings from before they
        # were taken off it.
        bot = make_ping_bot(*range(100, 100 + PING_ROLE_OPTION_LIMIT))

        options = _ping_role_options(bot, guild, (138, 139))

        assert len(options) == PING_ROLE_OPTION_LIMIT
        # The event's own roles come first, so the cut never drops them.
        assert values_of(options)[:2] == ["138", "139"]


class TestPingRolesInTheDetailsModal:
    def test_the_picker_is_the_modals_fifth_question(self) -> None:
        modal = EventDetailsModal(
            ping_bot(),
            EventDraft(leader_discord_id=42),
            ping_guild(),
        )

        # Discord allows a modal five components, so the roles are asked up
        # front rather than behind "Change something".
        assert len(modal.children) == 5
        assert modal.ping_roles is not None
        assert option_values(modal.ping_roles) == ["10", "20", "30"]

    def test_no_more_than_three_roles_may_be_picked(self) -> None:
        modal = EventDetailsModal(
            ping_bot(),
            EventDraft(leader_discord_id=42),
            ping_guild(),
        )

        assert modal.ping_roles is not None
        assert modal.ping_roles.max_values == MAX_PING_ROLES
        # Picking none is a valid answer, so the question stays optional.
        assert modal.ping_roles.min_values == 0
        assert modal.ping_roles.required is False

    def test_no_pingable_roles_means_no_picker(self) -> None:
        # Discord refuses a select with no options, and there is nothing to
        # choose from anyway.
        modal = EventDetailsModal(
            make_ping_bot(),
            EventDraft(leader_discord_id=42),
            ping_guild(),
        )

        assert modal.ping_roles is None
        assert len(modal.children) == 4

    def test_max_values_never_exceeds_the_offered_roles(self) -> None:
        guild = cast(Any, FakeRoleGuild(FakeRole(10, "Fractals")))

        modal = EventDetailsModal(
            ping_bot(),
            EventDraft(leader_discord_id=42),
            guild,
        )

        assert modal.ping_roles is not None
        assert modal.ping_roles.max_values == 1

    async def test_submit_stores_the_picked_roles(self) -> None:
        draft = EventDraft(leader_discord_id=42)
        modal = EventDetailsModal(ping_bot(), draft, ping_guild())
        modal.category._values = ["Raid"]
        modal.title_input._value = "Kitty Cleanup"
        modal.description_input._value = "Bring food."
        cast(Any, modal.channel)._values = [SimpleNamespace(id=1234)]
        assert modal.ping_roles is not None
        modal.ping_roles._values = ["20", "10"]

        await modal.on_submit(make_interaction())

        assert draft.ping_role_ids == (20, 10)

    async def test_submit_with_nothing_picked_clears_the_roles(self) -> None:
        draft = EventDraft(leader_discord_id=42, ping_role_ids=(20,))
        modal = EventDetailsModal(ping_bot(), draft, ping_guild())
        modal.category._values = ["Raid"]
        modal.title_input._value = "Kitty Cleanup"
        modal.description_input._value = "Bring food."
        cast(Any, modal.channel)._values = [SimpleNamespace(id=1234)]
        assert modal.ping_roles is not None
        modal.ping_roles._values = []

        await modal.on_submit(make_interaction())

        # The picker was shown with the roles pre-selected, so deselecting them
        # is how they are taken off the event.
        assert draft.ping_role_ids == ()

    async def test_submit_without_a_picker_leaves_the_roles_alone(
        self,
    ) -> None:
        # With no pingable roles there is no picker, which must not be read as
        # "the commander cleared the roles".
        draft = EventDraft(leader_discord_id=42, ping_role_ids=(20,))
        modal = EventDetailsModal(make_bot(), draft)
        modal.category._values = ["Raid"]
        modal.title_input._value = "Kitty Cleanup"
        modal.description_input._value = "Bring food."
        cast(Any, modal.channel)._values = [SimpleNamespace(id=1234)]

        await modal.on_submit(make_interaction())

        assert draft.ping_role_ids == (20,)

    async def test_a_role_that_was_not_offered_is_refused(self) -> None:
        # A modal submission is a client-supplied payload, so the picker's
        # options - not the payload - decide which roles an event may carry.
        draft = EventDraft(leader_discord_id=42)
        modal = EventDetailsModal(ping_bot(), draft, ping_guild())
        modal.category._values = ["Raid"]
        modal.title_input._value = "Kitty Cleanup"
        modal.description_input._value = "Bring food."
        cast(Any, modal.channel)._values = [SimpleNamespace(id=1234)]
        assert modal.ping_roles is not None
        # 40 is the officer role, which the picker never offered.
        modal.ping_roles._values = ["40", "20"]

        await modal.on_submit(make_interaction())

        assert draft.ping_role_ids == (20,)

    async def test_a_rejected_destination_keeps_the_picked_roles(self) -> None:
        draft = EventDraft(leader_discord_id=42)
        guild = ping_guild()
        bot = make_destination_bot()
        bot._config = default_config(event_ping_role_ids=PINGABLE_ROLE_IDS)
        modal = EventDetailsModal(bot, draft, guild)
        modal.category._values = ["Raid"]
        modal.title_input._value = "Kitty Cleanup"
        modal.description_input._value = "Bring food."
        cast(Any, modal.channel)._values = [make_channel_thread()]
        assert modal.ping_roles is not None
        modal.ping_roles._values = ["20"]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.ping_role_ids == (20,)
        # The retry modal reopens with the roles still picked, so only the
        # destination has to be answered again.
        retry = interaction.response.send_message.await_args.kwargs["view"]
        retried = retry.build_modal()
        assert retried.ping_roles is not None
        assert [
            option.value
            for option in retried.ping_roles.options
            if option.default
        ] == ["20"]


class TestPingRolesInTheChangeFlow:
    def make_draft(self) -> EventDraft:
        return EventDraft(
            leader_discord_id=42,
            category=EventCategory.RAID,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
        )

    def test_the_full_change_list_offers_the_roles(self) -> None:
        assert "ping_roles" in [
            option.value for option in ChangeFieldSelect().options
        ]

    async def test_choosing_it_opens_the_picker(self) -> None:
        draft = self.make_draft()
        view = ChangeFieldView(ping_bot(), draft)
        interaction = make_interaction(
            message=ephemeral_message(),
            guild=ping_guild(),
        )

        await view.handle_choice(interaction, "ping_roles")

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], PingRolesPickView)
        select = next(
            item
            for item in kwargs["view"].children
            if isinstance(item, PingRolesSelect)
        )
        assert option_values(select) == ["10", "20", "30"]

    async def test_no_pingable_roles_says_so(self) -> None:
        draft = self.make_draft()
        view = ChangeFieldView(make_ping_bot(), draft)
        interaction = make_interaction(
            message=ephemeral_message(),
            guild=ping_guild(),
        )

        await view.handle_choice(interaction, "ping_roles")

        kwargs = interaction.response.edit_message.await_args.kwargs
        # A picker with no options is a payload Discord refuses, so the
        # commander is told why, and who can fix it, and put back on the
        # preview.
        assert "/settings roles event_ping" in kwargs["content"]
        assert isinstance(kwargs["view"], EventConfirmView)

    async def test_picking_roles_returns_to_the_preview(self) -> None:
        draft = self.make_draft()
        view = PingRolesPickView(
            make_bot(),
            draft,
            _ping_role_options(ping_bot(), ping_guild(), ()),
        )
        interaction = make_interaction(message=ephemeral_message())

        await view.pick(interaction, (10, 20))

        assert draft.ping_role_ids == (10, 20)
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventConfirmView)

    async def test_the_picker_refuses_a_role_it_did_not_offer(self) -> None:
        draft = self.make_draft()
        view = PingRolesPickView(
            make_bot(),
            draft,
            _ping_role_options(ping_bot(), ping_guild(), ()),
        )
        select = next(
            item for item in view.children if isinstance(item, PingRolesSelect)
        )
        select._values = ["40", "10"]

        await select.callback(make_interaction(message=ephemeral_message()))

        assert draft.ping_role_ids == (10,)

    async def test_a_retained_role_may_still_be_picked(self) -> None:
        # It was taken off the list but the event already pings it, so the
        # picker offers it and picking it is honoured. Whether it is still
        # *notified* is settled against the list when the post goes out.
        draft = replace(self.make_draft(), ping_role_ids=(40,))
        view = PingRolesPickView(
            make_bot(),
            draft,
            _ping_role_options(ping_bot(), ping_guild(), (40,)),
        )
        select = next(
            item for item in view.children if isinstance(item, PingRolesSelect)
        )
        select._values = ["40"]

        await select.callback(make_interaction(message=ephemeral_message()))

        assert draft.ping_role_ids == (40,)

    async def test_picking_nothing_clears_the_roles(self) -> None:
        draft = replace(self.make_draft(), ping_role_ids=(10,))
        view = PingRolesPickView(
            make_bot(),
            draft,
            _ping_role_options(ping_bot(), ping_guild(), (10,)),
        )
        interaction = make_interaction(message=ephemeral_message())

        await view.pick(interaction, ())

        assert draft.ping_role_ids == ()

    def test_the_preview_says_which_roles_will_be_pinged(self) -> None:
        draft = replace(self.make_draft(), ping_role_ids=(10, 20))

        embeds, _ = build_event_preview(make_bot(), draft)

        # Mentions inside an embed never notify anybody, so the preview can
        # show them as role chips without pinging the server.
        assert "<@&10> <@&20>" in cast(str, embeds[1].description)

    def test_the_preview_says_when_nothing_will_be_pinged(self) -> None:
        embeds, _ = build_event_preview(make_bot(), self.make_draft())

        assert "No roles are pinged" in cast(str, embeds[1].description)

    def test_the_step_one_preview_says_it_too(self) -> None:
        draft = EventDraft(
            leader_discord_id=42,
            category=EventCategory.RAID,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
            ping_role_ids=(10,),
        )

        embeds, _ = build_event_preview(make_bot(), draft)

        assert "<@&10>" in cast(str, embeds[1].description)


class TestEventDetailsConfirmView:
    def make_draft(self) -> EventDraft:
        return EventDraft(
            leader_discord_id=42,
            category=EventCategory.RAID,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
        )

    def buttons(self, view: discord.ui.View) -> list[str]:
        return [
            cast(str, item.label)
            for item in view.children
            if isinstance(item, discord.ui.Button)
        ]

    def test_offers_next_and_change_something(self) -> None:
        view = EventDetailsConfirmView(make_bot(), self.make_draft())

        assert set(self.buttons(view)) == {"Next", "Change something"}

    async def test_next_opens_the_schedule_modal(self) -> None:
        draft = self.make_draft()
        view = EventDetailsConfirmView(make_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await cast(Any, view.next_step.callback)(interaction)

        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        assert isinstance(modal, EventScheduleModal)

    async def test_change_something_only_offers_entered_fields(self) -> None:
        draft = self.make_draft()
        view = EventDetailsConfirmView(make_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await cast(Any, view.change_something.callback)(interaction)

        kwargs = interaction.response.send_message.await_args.kwargs
        change_view = kwargs["view"]
        assert isinstance(change_view, ChangeFieldView)
        select = next(
            item
            for item in change_view.children
            if isinstance(item, ChangeFieldSelect)
        )
        # The schedule and repeat questions have not been asked yet, so they
        # cannot be answered out of order from this preview.
        assert [option.value for option in select.options] == [
            "category",
            "title",
            "description",
            "channel",
            "leader",
            "ping_roles",
        ]

    async def test_a_change_returns_to_the_details_preview(self) -> None:
        draft = self.make_draft()
        view = CategoryPickView(make_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await view.pick(interaction, EventCategory.FRACTAL)

        assert draft.category is EventCategory.FRACTAL
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventDetailsConfirmView)
        assert len(kwargs["embeds"]) == 2

    def test_a_complete_draft_gets_the_full_preview(self) -> None:
        draft = replace(
            self.make_draft(),
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
        )

        _, view = build_event_preview(make_bot(), draft)

        assert isinstance(view, EventConfirmView)


class TestEventPreviewLogging:
    """The preview embeds carry the event; the log must not."""

    TITLE = "SECRET EVENT TITLE"
    DESCRIPTION = "SECRET EVENT DESCRIPTION"

    def make_draft(self, complete: bool) -> EventDraft:
        draft = EventDraft(
            leader_discord_id=42,
            category=EventCategory.RAID,
            title=self.TITLE,
            description=self.DESCRIPTION,
            channel_id=1234,
        )
        if not complete:
            return draft
        return replace(
            draft,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            start_text=FUTURE_START_TEXT,
            duration_minutes=90,
            duration_text="01:30",
        )

    async def test_details_preview_logging_omits_the_event_content(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        draft = EventDraft(leader_discord_id=42)
        modal = EventDetailsModal(make_bot(), draft)
        modal.category._values = ["Raid"]
        modal.title_input._value = self.TITLE
        modal.description_input._value = self.DESCRIPTION
        cast(Any, modal.channel)._values = [SimpleNamespace(id=1234)]
        interaction = make_interaction()

        with caplog.at_level("DEBUG"):
            await modal.on_submit(interaction)

        assert self.TITLE not in caplog.text
        assert self.DESCRIPTION not in caplog.text
        # The step is still traceable end to end, including which preview the
        # commander was shown.
        assert "Event details step submitted" in caplog.text
        assert "Sending event preview" in caplog.text
        assert "complete=False" in caplog.text

    async def test_full_preview_logging_omits_the_event_content(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        draft = self.make_draft(complete=True)
        interaction = make_interaction()

        with caplog.at_level("DEBUG"):
            await send_event_preview(make_bot(), interaction, draft)

        assert self.TITLE not in caplog.text
        assert self.DESCRIPTION not in caplog.text
        assert "Sending event preview" in caplog.text
        assert "complete=True" in caplog.text

    async def test_next_step_logging_omits_the_event_content(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        draft = self.make_draft(complete=False)
        view = EventDetailsConfirmView(make_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        with caplog.at_level("DEBUG"):
            await cast(Any, view.next_step.callback)(interaction)

        assert self.TITLE not in caplog.text
        assert self.DESCRIPTION not in caplog.text
        assert "continued to the schedule step" in caplog.text


class TestEventScheduleModal:
    def make_draft(self) -> EventDraft:
        return EventDraft(
            leader_discord_id=42,
            category=EventCategory.FRACTAL,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
        )

    async def test_submit_without_repeat_shows_the_preview(self) -> None:
        draft = self.make_draft()
        modal = EventScheduleModal(make_bot(), draft)
        modal.start_input._value = FUTURE_START_TEXT
        modal.duration_input._value = "01:30"
        modal.repeat._values = ["no"]
        modal.mentee._values = ["no"]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.start_time == datetime(2107, 1, 30, 20, 0, tzinfo=UTC)
        assert draft.duration_minutes == 90
        assert draft.repeat_frequency is RepeatFrequency.NONE
        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        kwargs = interaction.response.send_message.await_args.kwargs
        assert len(kwargs["embeds"]) == 2

    async def test_submit_with_repeat_offers_step_three(self) -> None:
        draft = self.make_draft()
        modal = EventScheduleModal(make_bot(), draft)
        modal.start_input._value = FUTURE_START_TEXT
        modal.duration_input._value = "01:30"
        modal.repeat._values = ["yes"]
        modal.mentee._values = ["no"]
        interaction = make_interaction(message=ephemeral_message())

        await modal.on_submit(interaction)

        interaction.response.edit_message.assert_awaited_once()
        assert interaction.response.edit_message.await_args is not None
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "Step 3" in kwargs["content"]

    async def test_submit_rejects_past_start_times_with_retry(self) -> None:
        draft = self.make_draft()
        modal = EventScheduleModal(make_bot(), draft)
        modal.start_input._value = "01.30.2007 20:00"
        modal.duration_input._value = "01:30"
        modal.repeat._values = ["no"]
        modal.mentee._values = ["no"]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.start_time is None
        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        text = interaction.response.send_message.await_args.args[0]
        assert "in the future" in text
        assert "Try again" in text

    async def test_submit_rejects_bad_duration_with_retry(self) -> None:
        draft = self.make_draft()
        modal = EventScheduleModal(make_bot(), draft)
        modal.start_input._value = FUTURE_START_TEXT
        modal.duration_input._value = "ninety"
        modal.repeat._values = ["no"]
        modal.mentee._values = ["no"]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.duration_minutes is None
        interaction.response.send_message.assert_awaited_once()

    def test_requirements_are_optional_and_described(self) -> None:
        modal = EventScheduleModal(make_bot(), self.make_draft())
        labels = [
            item
            for item in modal.children
            if isinstance(item, discord.ui.Label)
        ]

        (requirements,) = (
            label
            for label in labels
            if label.component is modal.requirements_input
        )
        assert requirements.text == "Requirements"
        assert (
            requirements.description
            == "Event Requirements (Leave blank for none)"
        )
        assert requirements.component is modal.requirements_input
        assert modal.requirements_input.required is False

    async def test_submit_stores_the_requirements(self) -> None:
        draft = self.make_draft()
        modal = EventScheduleModal(make_bot(), draft)
        modal.start_input._value = FUTURE_START_TEXT
        modal.duration_input._value = "01:30"
        modal.repeat._values = ["no"]
        modal.mentee._values = ["no"]
        modal.requirements_input._value = "  Level 80, exotic gear  "
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.requirements == "Level 80, exotic gear"
        assert draft.to_event().requirements == "Level 80, exotic gear"

    async def test_submit_with_blank_requirements_leaves_none(self) -> None:
        draft = self.make_draft()
        modal = EventScheduleModal(make_bot(), draft)
        modal.start_input._value = FUTURE_START_TEXT
        modal.duration_input._value = "01:30"
        modal.repeat._values = ["no"]
        modal.mentee._values = ["no"]
        modal.requirements_input._value = "   "
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.requirements == ""

    def test_reopening_prefills_the_requirements(self) -> None:
        draft = self.make_draft()
        draft.requirements = "Bring food."

        modal = EventScheduleModal(make_bot(), draft)

        assert modal.requirements_input.default == "Bring food."


class TestModalComponentLimits:
    """Discord rejects an over-long label with a 400 at send_modal time.

    Nothing in the type system or the library catches it, so every modal in
    the event flow is built here and measured against Discord's limits.
    """

    # https://discord.com/developers/docs/components/reference
    LABEL_MAX_LENGTH = 45
    DESCRIPTION_MAX_LENGTH = 100

    def make_draft(self) -> EventDraft:
        return EventDraft(
            leader_discord_id=42,
            category=EventCategory.FRACTAL,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            start_text=FUTURE_START_TEXT,
            duration_minutes=90,
            duration_text="01:30",
            repeat_frequency=RepeatFrequency.DAILY,
        )

    def modals(self) -> list[discord.ui.Modal]:
        bot = make_bot()
        return [
            EventDetailsModal(bot, self.make_draft()),
            EventScheduleModal(bot, self.make_draft()),
            EventRepeatModal(bot, self.make_draft()),
            *(
                EventFieldEditModal(bot, self.make_draft(), field_name)
                for field_name in (
                    "title",
                    "description",
                    "start",
                    "duration",
                    "requirements",
                    "max_participants",
                )
            ),
        ]

    def test_labels_are_within_discord_limits(self) -> None:
        for modal in self.modals():
            labels = [
                item
                for item in modal.children
                if isinstance(item, discord.ui.Label)
            ]
            assert labels
            for label in labels:
                assert 1 <= len(label.text) <= self.LABEL_MAX_LENGTH, (
                    f"{type(modal).__name__} label {label.text!r} is "
                    f"{len(label.text)} characters"
                )
                if label.description is not None:
                    assert (
                        1
                        <= len(label.description)
                        <= self.DESCRIPTION_MAX_LENGTH
                    ), (
                        f"{type(modal).__name__} description "
                        f"{label.description!r} is "
                        f"{len(label.description)} characters"
                    )


class TestEventRepeatModal:
    def make_draft(self) -> EventDraft:
        return EventDraft(
            leader_discord_id=42,
            category=EventCategory.FRACTAL,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            start_text=FUTURE_START_TEXT,
            duration_minutes=90,
            duration_text="01:30",
            repeat_frequency=RepeatFrequency.DAILY,
        )

    async def test_submit_weekly_days_shows_the_preview(self) -> None:
        draft = self.make_draft()
        modal = EventRepeatModal(make_bot(), draft)
        modal.frequency._values = ["weekly"]
        modal.days_input._value = "Sunday, Wednesday"
        modal.delete_previous._values = ["yes"]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.repeat_frequency is RepeatFrequency.WEEKLY
        assert draft.repeat_days == (2, 6)
        assert draft.delete_previous_on_repeat is True
        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        assert "removing the previous post" in kwargs["embeds"][1].description

    async def test_submit_invalid_days_offers_retry(self) -> None:
        draft = self.make_draft()
        modal = EventRepeatModal(make_bot(), draft)
        modal.frequency._values = ["monthly"]
        modal.days_input._value = "first"
        modal.delete_previous._values = ["no"]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.repeat_days == ()
        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        assert (
            "Try again"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_invalid_days_leave_the_draft_untouched(self) -> None:
        # A frequency stored without its days would describe an event that
        # repeats on no day at all. next_occurrence_start raises on one of
        # those, and that aborts the whole maintenance pass, so it must never
        # reach a draft a still-open preview could post.
        draft = replace(
            self.make_draft(),
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days_text="",
            delete_previous_on_repeat=False,
        )
        modal = EventRepeatModal(make_bot(), draft)
        modal.frequency._values = ["weekly"]
        modal.days_input._value = "someday"
        modal.delete_previous._values = ["yes"]

        await modal.on_submit(make_interaction())

        assert draft.repeat_frequency is RepeatFrequency.NONE
        assert draft.repeat_days == ()
        assert draft.repeat_days_text == ""
        assert draft.delete_previous_on_repeat is False

    async def test_a_rejected_attempt_refills_the_retry_modal(self) -> None:
        # The draft never took the answers on, so the retry has to carry them.
        draft = replace(
            self.make_draft(),
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days_text="",
        )
        modal = EventRepeatModal(make_bot(), draft)
        modal.frequency._values = ["weekly"]
        modal.days_input._value = "someday"
        modal.delete_previous._values = ["yes"]
        interaction = make_interaction()

        await modal.on_submit(interaction)

        retry = interaction.response.send_message.await_args.kwargs["view"]
        refilled = cast(EventRepeatModal, retry.build_modal())
        assert refilled.days_input.default == "someday"
        assert [
            option.value
            for option in refilled.frequency.options
            if option.default
        ] == ["weekly"]
        assert [
            option.value
            for option in refilled.delete_previous.options
            if option.default
        ] == ["yes"]

    async def test_a_stale_preview_cannot_post_a_dayless_repeat(self) -> None:
        # The rejection message is not the only live message: a preview from an
        # earlier step shares the draft and can still complete it.
        draft = replace(
            self.make_draft(),
            repeat_frequency=RepeatFrequency.NONE,
        )
        modal = EventRepeatModal(make_bot(), draft)
        modal.frequency._values = ["weekly"]
        modal.days_input._value = "someday"
        modal.delete_previous._values = ["no"]
        await modal.on_submit(make_interaction())

        event = draft.to_event()

        assert event.repeat_frequency is RepeatFrequency.NONE
        with pytest.raises(ValueError, match="no next occurrence"):
            next_occurrence_start(
                event.repeat_frequency,
                event.repeat_days,
                event.start_time,
                ZoneInfo("UTC"),
            )

    def test_an_unanswered_frequency_preselects_nothing(self) -> None:
        draft = replace(
            self.make_draft(),
            repeat_frequency=RepeatFrequency.NONE,
        )

        modal = EventRepeatModal(make_bot(), draft)

        # Required with nothing preselected: the commander has to choose a
        # frequency, so none can be inherited from a placeholder.
        assert modal.frequency.required
        assert not any(option.default for option in modal.frequency.options)


class TestUnansweredRepeatSettings:
    """Saying "yes, it repeats" must not itself put a frequency on the draft.

    A preview left open at an earlier step keeps working off the same draft, so
    a frequency written before the repeat modal is answered could be posted
    from there without anyone having chosen it.
    """

    def make_draft(self) -> EventDraft:
        return EventDraft(
            leader_discord_id=42,
            category=EventCategory.RAID,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
        )

    async def test_schedule_step_leaves_the_frequency_unset(self) -> None:
        draft = self.make_draft()
        modal = EventScheduleModal(make_bot(), draft)
        modal.start_input._value = FUTURE_START_TEXT
        modal.duration_input._value = "01:30"
        modal.repeat._values = ["yes"]
        modal.mentee._values = ["no"]
        interaction = make_interaction(message=ephemeral_message())

        await modal.on_submit(interaction)

        assert "Step 3" in (
            interaction.response.edit_message.await_args.kwargs["content"]
        )
        assert draft.repeat_frequency is RepeatFrequency.NONE

    async def test_repeat_choice_leaves_the_frequency_unset(self) -> None:
        draft = replace(
            self.make_draft(),
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
        )
        view = RepeatChoiceView(make_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await cast(Any, view.repeat_yes.callback)(interaction)

        interaction.response.send_modal.assert_awaited_once()
        assert draft.repeat_frequency is RepeatFrequency.NONE

    async def test_an_abandoned_repeat_step_previews_as_non_repeating(
        self,
    ) -> None:
        # The step-three prompt is not the only live message: a preview from an
        # earlier step can still complete the draft. What it offers to post has
        # to be what it shows.
        draft = self.make_draft()
        schedule = EventScheduleModal(make_bot(), draft)
        schedule.start_input._value = FUTURE_START_TEXT
        schedule.duration_input._value = "01:30"
        schedule.repeat._values = ["yes"]
        schedule.mentee._values = ["no"]
        await schedule.on_submit(make_interaction(message=ephemeral_message()))

        embeds, view = build_event_preview(make_bot(), draft)

        assert isinstance(view, EventConfirmView)
        assert "Does not repeat" in cast(str, embeds[1].description)
        assert draft.to_event().repeat_frequency is RepeatFrequency.NONE


@pytest.fixture
def store(tmp_path: Path):
    store = EventStore(str(tmp_path / "gw2bot.db"))
    yield store
    store.close()


@pytest.fixture
def channel() -> FakeChannel:
    return FakeChannel()


@pytest.fixture
def fake_bot(store: EventStore, channel: FakeChannel) -> Any:
    return cast(Any, FakeBot(store, channel))


def make_complete_draft() -> EventDraft:
    return EventDraft(
        leader_discord_id=42,
        category=EventCategory.FRACTAL,
        title="Kitty Cleanup",
        description="Bring food.",
        channel_id=1234,
        start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
        duration_minutes=90,
    )


async def capture_console(
    capsys: pytest.CaptureFixture[str],
    secret: str,
    workflow: Any,
) -> str:
    """Run a workflow under the bot's redacting logging; return the console."""
    root_logger = logging.getLogger()
    app_logger = logging.getLogger("gw2bot")
    previous_handlers = list(root_logger.handlers)
    previous_root_level = root_logger.level
    previous_app_level = app_logger.level
    try:
        configure_logging(True, SecretRegistry((secret,)))
        await workflow
        return capsys.readouterr().err
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
            handler.close()
        for handler in previous_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(previous_root_level)
        app_logger.setLevel(previous_app_level)


async def press_post(
    view: EventConfirmView,
    interaction: Any,
    role: EventRole = EventRole.DPS,
) -> None:
    """Press Post event, answering the leader's role question when asked."""
    await view.post_event.callback(interaction)
    asked = interaction.response.edit_message.await_args
    if asked is not None and isinstance(
        asked.kwargs.get("view"),
        LeaderRolePickView,
    ):
        await view.post_with_leader(interaction, role, ())


class TestPostEventButton:
    async def test_failed_post_cleans_up_and_a_retry_posts_once(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        channel.send_error = forbidden_error(50001)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()
        interaction.edit_original_response = AsyncMock()

        await press_post(view, interaction)

        assert not draft.posted
        assert channel.sent == []
        assert store.get_unposted_occurrences() == []
        interaction.followup.send.assert_awaited_once()
        assert interaction.followup.send.await_args is not None
        assert (
            "could not be posted"
            in interaction.followup.send.await_args.args[0]
        )
        # The Post event button must be restored so the user can retry
        # from the same preview rather than restarting /event new.
        interaction.edit_original_response.assert_awaited_once_with(view=view)

        retry_interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        retry_interaction.followup.send = AsyncMock()
        retry_interaction.edit_original_response = AsyncMock()

        await press_post(view, retry_interaction)

        assert draft.posted
        assert len(channel.sent) == 1
        posted = store.get_posted_unfinished_occurrences()
        assert len(posted) == 1
        events = {
            store.get_event(occurrence.event_id).event_id  # type: ignore[union-attr]
            for occurrence in posted
        }
        assert len(events) == 1

    async def test_a_cancellation_racing_the_first_post_leaves_nothing_behind(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = replace(
            make_complete_draft(),
            repeat_frequency=RepeatFrequency.DAILY,
        )
        view = EventConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()
        interaction.edit_original_response = AsyncMock()

        async def cancel_while_the_message_is_in_flight(**kwargs: Any) -> Any:
            # Only the first send is interrupted; the cancellation's own post
            # of the successor goes through the plain channel.
            channel.send = plain_send  # type: ignore[method-assign]
            message = await plain_send(**kwargs)
            # Another commander cancels this run inside the send: the row is
            # gone and its successor is seeded and posted in its place.
            pending = store.get_unposted_occurrences()[0]
            stored_event = store.get_event(pending.event_id)
            assert stored_event is not None
            await cancel_occurrence(fake_bot, stored_event, pending)
            return message

        plain_send = channel.send
        # type: ignore[method-assign] - the fake channel stands in for Discord.
        channel.send = cancel_while_the_message_is_in_flight  # type: ignore

        await press_post(view, interaction)

        # The event is torn down, and every message that went out with it -
        # the one this post sent and the successor the cancellation posted -
        # is deleted rather than left in the channel with no rows behind it.
        assert not draft.posted
        assert store.get_event_occurrences(1) == []
        # The post whose row vanished is deleted by the send that made it, and
        # the successor's post - which does have stored ids - through the
        # channel, so both are gone.
        channel.sent[0]["message"].delete.assert_awaited_once()
        channel.partial_message.delete.assert_awaited()
        assert interaction.followup.send.await_args is not None
        assert (
            "could not be posted"
            in interaction.followup.send.await_args.args[0]
        )

    async def test_successful_post_stores_and_sends_once(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()

        await press_post(view, interaction)

        assert draft.posted
        assert len(channel.sent) == 1
        assert len(store.get_posted_unfinished_occurrences()) == 1

    async def test_failed_save_restores_post_controls(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        store.create_event = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()
        interaction.edit_original_response = AsyncMock()

        await press_post(view, interaction)

        assert not draft.posted
        interaction.followup.send.assert_awaited_once()
        assert interaction.followup.send.await_args is not None
        assert (
            "could not be saved"
            in interaction.followup.send.await_args.args[0]
        )
        interaction.edit_original_response.assert_awaited_once_with(view=view)

    async def test_post_rejected_when_creator_role_revoked(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        # The preview was opened earlier, but the creator role is gone now.
        interaction = make_interaction(message=ephemeral_message())

        await press_post(view, interaction)

        assert not draft.posted
        assert channel.sent == []
        assert store.get_unposted_occurrences() == []
        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        assert (
            "required role"
            in interaction.response.send_message.await_args.args[0]
        )


class TestLeaderSignedUpOnPost:
    def make_post_interaction(self) -> Any:
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def test_a_role_event_asks_the_leader_before_posting(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        interaction = self.make_post_interaction()

        await view.post_event.callback(interaction)

        # Nothing is saved or sent until the leader has answered.
        assert not draft.posted
        assert channel.sent == []
        assert store.get_event(1) is None
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], LeaderRolePickView)
        assert "You lead this event" in kwargs["content"]
        # The preview stays above the pickers.
        assert "embeds" not in kwargs

    async def test_picked_roles_seat_the_leader_on_the_first_post(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        await view.post_event.callback(self.make_post_interaction())
        picker = LeaderRolePickView(view)

        pick = self.make_post_interaction()
        await picker.pick(pick, EventRole.ALACRITY_HEAL)
        flex = pick.response.edit_message.await_args.kwargs["view"]
        assert isinstance(flex, LeaderFlexRolesView)
        assert channel.sent == []
        answer = self.make_post_interaction()
        await flex.pick(answer, (EventRole.DPS,))

        assert draft.posted
        assert len(channel.sent) == 1
        occurrence = store.get_posted_unfinished_occurrences()[0]
        signup = store.get_signup(occurrence.occurrence_id, 42)
        assert signup is not None
        assert signup.role is EventRole.ALACRITY_HEAL
        assert signup.flex_roles == (EventRole.DPS,)
        assert signup.assigned_role is EventRole.ALACRITY_HEAL
        assert not signup.waitlisted
        # The leader is listed on the post from the start, and subscribed to
        # the thread it opened.
        embed = channel.sent[0]["embed"]
        assert any("<@42>" in str(field.value) for field in embed.fields)
        channel.thread.add_user.assert_awaited_once()
        assert channel.thread.add_user.await_args is not None
        assert channel.thread.add_user.await_args.args[0].id == 42
        message = answer.followup.send.await_args.args[0]
        assert "signed up for it as **Alacrity Heal**" in message
        # A one-off event has no later runs to sign the leader up for.
        assert store.get_auto_signup(1, 42) is None

    async def test_skipping_flex_roles_still_posts(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        flex = LeaderFlexRolesView(
            view,
            draft.to_event().capacity,
            EventRole.DPS,
        )

        await flex.skip.callback(self.make_post_interaction())

        occurrence = store.get_posted_unfinished_occurrences()[0]
        signup = store.get_signup(occurrence.occurrence_id, 42)
        assert signup is not None
        assert signup.role is EventRole.DPS
        assert signup.flex_roles == ()

    async def test_a_headcount_event_posts_with_the_leader_without_asking(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = replace(make_complete_draft(), category=EventCategory.WVW)
        view = EventConfirmView(fake_bot, draft)
        interaction = self.make_post_interaction()

        await view.post_event.callback(interaction)

        assert len(channel.sent) == 1
        occurrence = store.get_posted_unfinished_occurrences()[0]
        signup = store.get_signup(occurrence.occurrence_id, 42)
        assert signup is not None
        assert signup.role is None
        assert not signup.waitlisted
        message = interaction.followup.send.await_args.args[0]
        assert "You lead it, so you are signed up for it." in message

    async def test_a_repeating_event_signs_the_leader_up_for_every_run(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        draft = replace(
            make_complete_draft(),
            repeat_frequency=RepeatFrequency.DAILY,
        )
        view = EventConfirmView(fake_bot, draft)
        interaction = self.make_post_interaction()

        await view.post_with_leader(
            interaction,
            EventRole.QUICKNESS_DPS,
            (EventRole.DPS,),
        )

        auto = store.get_auto_signup(1, 42)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.YES
        assert auto.role is EventRole.QUICKNESS_DPS
        assert auto.flex_roles == (EventRole.DPS,)
        message = interaction.followup.send.await_args.args[0]
        assert "every run of it automatically" in message

    async def test_a_category_given_roles_meanwhile_asks_for_them(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # Post event was pressed on a headcount event, and the category was
        # changed to a role-based one from the preview before it went out.
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        interaction = self.make_post_interaction()

        await view.post_with_leader(interaction, None, ())

        assert channel.sent == []
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], LeaderRolePickView)
        assert "now has roles" in kwargs["content"]

    async def test_roles_the_category_cannot_seat_are_settled_on_post(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Picked for a fractal, posted as a dungeon, which seats no heals.
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        draft.category = EventCategory.DUNGEON

        await view.post_with_leader(
            self.make_post_interaction(),
            EventRole.ALACRITY_HEAL,
            (EventRole.ALACRITY_DPS,),
        )

        occurrence = store.get_posted_unfinished_occurrences()[0]
        signup = store.get_signup(occurrence.occurrence_id, 42)
        assert signup is not None
        assert signup.role is EventRole.ALACRITY_DPS
        assert signup.assigned_role is EventRole.ALACRITY_DPS

    async def test_a_draft_led_by_somebody_else_posts_without_a_signup(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The commander handed the draft to member 55 from "Change something",
        # and only 55 can say which roles they will play.
        draft = replace(make_complete_draft(), leader_discord_id=55)
        view = EventConfirmView(fake_bot, draft)
        interaction = self.make_post_interaction()

        await view.post_event.callback(interaction)

        assert len(channel.sent) == 1
        occurrence = store.get_posted_unfinished_occurrences()[0]
        assert store.get_signups(occurrence.occurrence_id) == []
        channel.thread.add_user.assert_not_awaited()
        message = interaction.followup.send.await_args.args[0]
        assert "<@55> leads it and was not signed up" in message
        assert "later runs" not in message

    async def test_a_repeating_draft_led_by_somebody_else_says_what_follows(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        draft = replace(
            make_complete_draft(),
            leader_discord_id=55,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        view = EventConfirmView(fake_bot, draft)
        interaction = self.make_post_interaction()

        await view.post_event.callback(interaction)

        assert store.get_auto_signup(1, 55) is None
        message = interaction.followup.send.await_args.args[0]
        assert "<@55> leads it and was not signed up" in message
        assert "signs them up for its later runs automatically" in message

    async def test_a_headcount_draft_led_by_somebody_else_seats_the_leader(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A headcount event needs no roles, so the leader is signed up
        # whoever posts it.
        draft = replace(
            make_complete_draft(),
            category=EventCategory.WVW,
            leader_discord_id=55,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        view = EventConfirmView(fake_bot, draft)
        interaction = self.make_post_interaction()

        await view.post_event.callback(interaction)

        occurrence = store.get_posted_unfinished_occurrences()[0]
        signup = store.get_signup(occurrence.occurrence_id, 55)
        assert signup is not None
        assert not signup.waitlisted
        assert store.get_signup(occurrence.occurrence_id, 42) is None
        auto = store.get_auto_signup(1, 55)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.YES
        channel.thread.add_user.assert_awaited_once()
        assert channel.thread.add_user.await_args is not None
        assert channel.thread.add_user.await_args.args[0].id == 55
        message = interaction.followup.send.await_args.args[0]
        assert "<@55> leads it, so they are signed up for it." in message
        assert "They will be signed up for every run" in message

    async def test_a_picker_answered_after_the_post_does_nothing(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        await view.post_with_leader(
            self.make_post_interaction(),
            EventRole.DPS,
            (),
        )
        late = self.make_post_interaction()

        await view.post_with_leader(late, EventRole.DPS, ())

        assert len(channel.sent) == 1
        assert "already posted" in (
            late.response.send_message.await_args.args[0]
        )

    async def test_a_picker_answered_after_the_start_restores_the_preview(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The event was minutes away when Post event was pressed, and the
        # leader answered the pickers after it should have started. The
        # pickers took the preview's controls, so the refusal hands them
        # back: Change something is the way to a new date.
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        flex = LeaderFlexRolesView(
            view,
            draft.to_event().capacity,
            EventRole.DPS,
        )
        draft.start_time = datetime.now(UTC) - timedelta(minutes=1)
        interaction = self.make_post_interaction()

        await flex.skip.callback(interaction)

        assert channel.sent == []
        assert store.get_event(1) is None
        interaction.response.send_message.assert_not_awaited()
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert kwargs["view"] is view
        assert "no longer in the future" in kwargs["content"]

    async def test_a_preview_that_timed_out_is_restored_as_a_fresh_one(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The preview's own timeout ran out while the leader sat in the
        # pickers, and a view that has timed out no longer answers clicks.
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        flex = LeaderFlexRolesView(
            view,
            draft.to_event().capacity,
            EventRole.DPS,
        )
        view.stop()
        draft.start_time = datetime.now(UTC) - timedelta(minutes=1)
        interaction = self.make_post_interaction()

        await flex.skip.callback(interaction)

        restored = interaction.response.edit_message.await_args.kwargs["view"]
        assert isinstance(restored, EventConfirmView)
        assert restored is not view
        assert not restored.is_finished()
        assert restored._draft is draft

    async def test_a_picker_answered_after_the_post_drops_its_controls(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        flex = LeaderFlexRolesView(
            view,
            draft.to_event().capacity,
            EventRole.DPS,
        )
        await view.post_with_leader(
            self.make_post_interaction(),
            EventRole.DPS,
            (),
        )
        late = self.make_post_interaction()

        await flex.skip.callback(late)

        assert len(channel.sent) == 1
        kwargs = late.response.edit_message.await_args.kwargs
        assert kwargs["view"] is None
        assert kwargs["content"] == "This event was already posted."

    async def test_posting_logs_the_leader_seat_without_the_event(
        self,
        fake_bot: Any,
        store: EventStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        secret = str(EVENT_LOG_USER_ID)
        draft = replace(
            make_complete_draft(),
            leader_discord_id=EVENT_LOG_USER_ID,
            title="SECRET EVENT TITLE",
            description="SECRET EVENT DESCRIPTION",
            repeat_frequency=RepeatFrequency.DAILY,
        )
        view = EventConfirmView(fake_bot, draft)
        interaction = self.make_post_interaction()
        interaction.user = SimpleNamespace(
            id=EVENT_LOG_USER_ID,
            roles=[SimpleNamespace(id=EVENT_CREATE_ROLE_ID)],
        )

        async def post() -> None:
            await view.post_event.callback(interaction)
            picker = interaction.response.edit_message.await_args.kwargs[
                "view"
            ]
            await picker.pick(interaction, EventRole.ALACRITY_HEAL)
            flex = interaction.response.edit_message.await_args.kwargs["view"]
            await flex.skip.callback(interaction)

        console = await capture_console(capsys, secret, post())

        assert store.get_auto_signup(1, EVENT_LOG_USER_ID) is not None
        assert "Asking the leader for their roles before posting" in console
        assert "Leader role picked before posting" in console
        assert "Seated the leader of a new event" in console
        assert "leader_signed_up=True" in console
        assert "user_id=[REDACTED]" in console
        assert secret not in console
        assert "SECRET EVENT TITLE" not in console
        assert "SECRET EVENT DESCRIPTION" not in console

    async def test_a_failed_seat_cleans_up_and_restores_the_preview(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)
        store.add_signup = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )
        interaction = self.make_post_interaction()

        await view.post_with_leader(interaction, EventRole.DPS, ())

        assert not draft.posted
        assert channel.sent == []
        assert store.get_event(1) is None
        assert "could not be saved" in (
            interaction.followup.send.await_args.args[0]
        )
        interaction.edit_original_response.assert_awaited_once_with(view=view)


class TestRolePickSelect:
    def _make_role_flow(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> SignupFlow:
        event = store.create_event(
            category=EventCategory.RAID,
            title="Full quickness",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        # Fill both quickness slots so Quickness roles are full while
        # Alacrity and plain DPS remain open.
        for user_id, role in (
            (1, EventRole.QUICKNESS_HEAL),
            (2, EventRole.QUICKNESS_DPS),
        ):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=role,
                assigned_role=role,
                flex_roles=(),
                waitlisted=False,
            )
        return SignupFlow(fake_bot, event, occurrence, 42)

    def test_offers_full_roles_alongside_open_roles(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = self._make_role_flow(fake_bot, store)

        select = RolePickSelect(flow)
        labels = {option.value: option.label for option in select.options}

        # Every role the raid seats is selectable so a full preferred role
        # can fall back to an open flex role (or waitlist for a specific
        # role). Support is not one of them: a raid's heal seats are boon
        # seats.
        assert set(labels) == {
            role.value for role in EventRole if role is not EventRole.SUPPORT
        }
        assert labels[EventRole.QUICKNESS_HEAL.value] == "Quickness Heal (full)"
        assert labels[EventRole.QUICKNESS_DPS.value] == "Quickness DPS (full)"
        assert labels[EventRole.ALACRITY_HEAL.value] == "Alacrity Heal"
        assert labels[EventRole.DPS.value] == "Just DPS"

    def test_dungeon_pickers_exclude_healer_roles(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event = store.create_event(
            category=EventCategory.DUNGEON,
            title="Dungeon",
            description="Bring damage.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        flow = SignupFlow(fake_bot, event, occurrence, 42)
        dps_roles = {
            EventRole.DPS.value,
            EventRole.QUICKNESS_DPS.value,
            EventRole.ALACRITY_DPS.value,
        }

        role_values = {option.value for option in RolePickSelect(flow).options}
        assert role_values == dps_roles

        flow.role = EventRole.DPS
        flex_values = {
            option.value for option in FlexRolesSelect(flow).options
        }
        assert flex_values == dps_roles - {EventRole.DPS.value}

        add_values = {
            option.value
            for option in AddSignupsRoleSelect(event, []).options
        }
        assert add_values == dps_roles

    def test_pvp_pickers_offer_only_dps_and_support(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event = store.create_event(
            category=EventCategory.PVP,
            title="Ranked",
            description="Bring your build.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        flow = SignupFlow(fake_bot, event, occurrence, 42)
        pvp_roles = [EventRole.DPS.value, EventRole.SUPPORT.value]

        role_select = RolePickSelect(flow)
        assert [option.value for option in role_select.options] == pvp_roles
        assert {
            option.value: str(option.emoji) for option in role_select.options
        }[EventRole.SUPPORT.value] == "🩹"

        flow.role = EventRole.DPS
        flex_values = [
            option.value for option in FlexRolesSelect(flow).options
        ]
        assert flex_values == [EventRole.SUPPORT.value]

        add_values = [
            option.value
            for option in AddSignupsRoleSelect(event, []).options
        ]
        assert add_values == pvp_roles

    def test_boon_seat_held_by_a_flexer_is_not_labelled_full(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event = store.create_event(
            category=EventCategory.RAID,
            title="Flexible quickness",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        # Both quickness seats are occupied, but one holder can move to plain
        # DPS, so a rigid quickness signup would still be admitted.
        for user_id, role, flex_roles in (
            (1, EventRole.QUICKNESS_HEAL, ()),
            (2, EventRole.QUICKNESS_DPS, (EventRole.DPS,)),
        ):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=role,
                assigned_role=role,
                flex_roles=flex_roles,
                waitlisted=False,
            )
        flow = SignupFlow(fake_bot, event, occurrence, 42)

        select = RolePickSelect(flow)
        labels = {option.value: option.label for option in select.options}

        assert labels[EventRole.QUICKNESS_DPS.value] == "Quickness DPS"
        assert labels[EventRole.QUICKNESS_HEAL.value] == "Quickness Heal"

    def test_labels_all_roles_as_waitlist_when_roster_full(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="Packed fractal",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        # Fractal capacity is 1 healer and 4 dps; fill every slot.
        assignments = [
            EventRole.QUICKNESS_HEAL,
            EventRole.ALACRITY_DPS,
            EventRole.DPS,
            EventRole.DPS,
            EventRole.DPS,
        ]
        for user_id, role in enumerate(assignments, start=1):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=role,
                assigned_role=role,
                flex_roles=(),
                waitlisted=False,
            )
        flow = SignupFlow(fake_bot, event, occurrence, 99)

        select = RolePickSelect(flow)

        assert {option.value for option in select.options} == {
            role.value for role in EventRole if role is not EventRole.SUPPORT
        }
        assert all(
            option.label.endswith("(waitlist)") for option in select.options
        )


class TestSignOutFlow:
    def _make_ended_occurrence(self, store: EventStore) -> Any:
        past_start = datetime.now(UTC) - timedelta(hours=3)
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border skirmish",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=past_start,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        return event, occurrence

    async def test_confirm_after_end_keeps_roster(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._make_ended_occurrence(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=42,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=99,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )
        view = SignOutConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(message=ephemeral_message())

        await view.remove_me.callback(interaction)

        # The historical roster must be untouched: no removal of the active
        # participant and no promotion of the waitlisted one.
        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        waitlisted = store.get_signup(occurrence.occurrence_id, 99)
        assert waitlisted is not None
        assert waitlisted.waitlisted
        interaction.response.edit_message.assert_awaited_once()
        assert interaction.response.edit_message.await_args is not None
        assert (
            "already ended"
            in interaction.response.edit_message.await_args.kwargs["content"]
        )

    async def test_button_after_end_does_not_open_confirmation(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._make_ended_occurrence(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=42,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        button = EventSignOutButton(occurrence.occurrence_id)
        interaction = make_interaction(message=ephemeral_message())
        interaction.client = fake_bot

        await button.callback(interaction)

        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        assert (
            "already ended"
            in interaction.response.send_message.await_args.args[0]
        )

    def _make_live_occurrence(
        self,
        store: EventStore,
        repeat_frequency: RepeatFrequency = RepeatFrequency.DAILY,
    ) -> Any:
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border skirmish",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=7,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=repeat_frequency,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=42,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        return event, occurrence

    async def _sign_out(self, fake_bot: Any, event: Any, occurrence: Any) -> Any:
        view = SignOutConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(message=ephemeral_message())
        interaction.edit_original_response = AsyncMock()
        await view.remove_me.callback(interaction)
        return interaction

    async def test_sign_out_offers_to_disable_auto_signup(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Signing out only clears this occurrence, so a member with automatic
        # sign-up left on would be seated again on the next one.
        event, occurrence = self._make_live_occurrence(store)
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )

        interaction = await self._sign_out(fake_bot, event, occurrence)

        assert store.get_signup(occurrence.occurrence_id, 42) is None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert isinstance(kwargs["view"], DisableAutoSignupView)
        assert "You were removed from the event." in kwargs["content"]
        assert "Automatic sign-up is still on" in kwargs["content"]

    async def test_sign_out_reports_a_run_retired_during_the_check(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self._make_live_occurrence(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=11,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        # Somebody deleted the event post, so refreshing it after the check's
        # own removal answers NotFound - which retires the run outright, well
        # before its scheduled end.
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())
        fake_bot.guild = FakeGuild({42: "User 42"})

        interaction = await self._sign_out(fake_bot, event, occurrence)

        retired = store.get_occurrence(occurrence.occurrence_id)
        assert retired is not None
        assert retired.status is EventStatus.OVER
        # The roster was left alone, which is not the same as never having
        # been on it - and the scheduled end has not passed, so only the
        # stored status can say so.
        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "already ended" in content
        assert "not signed up" not in content

    async def test_sign_out_reports_a_duration_saved_during_the_check(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A run that is under way, so a shorter duration can put its end
        # behind us while the membership lookups are in flight.
        started = datetime.now(UTC) - timedelta(minutes=10)
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border skirmish",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=7,
            start_time=started,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, started)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=42,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        guild = FakeGuild({42: "User 42"})
        real_fetch = guild.fetch_member

        async def shorten_the_event(user_id: int) -> Any:
            store.update_event(
                event_id=event.event_id,
                category=event.category,
                title=event.title,
                description=event.description,
                channel_id=event.channel_id,
                leader_discord_id=event.leader_discord_id,
                start_time=event.start_time,
                duration_minutes=1,
                repeat_frequency=event.repeat_frequency,
                repeat_days=event.repeat_days,
            )
            return await real_fetch(user_id)

        guild.fetch_member = shorten_the_event  # type: ignore[method-assign]
        fake_bot.guild = guild

        interaction = await self._sign_out(fake_bot, event, occurrence)

        # The removal refused because the run is over by the duration the
        # event carries now. Judged by the one this view opened with, the
        # member would be told they were never signed up - with their signup
        # still sitting on the roster.
        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "already ended" in content
        assert "not signed up" not in content

    async def test_sign_out_answers_when_the_run_reread_is_refused(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._make_live_occurrence(store)
        fake_bot.guild = FakeGuild({42: "User 42"})
        real_get_event = store.get_event
        calls = {"count": 0}

        def refuse_after_the_check(event_id: int) -> Any:
            # The removal's own re-read is the first, and the view's
            # classification follows it.
            calls["count"] += 1
            if calls["count"] > 1:
                raise SQLAlchemyError("boom")
            return real_get_event(event_id)

        store.get_event = (  # type: ignore[method-assign]
            refuse_after_the_check
        )

        interaction = await self._sign_out(fake_bot, event, occurrence)

        # Telling the member they were never signed up would be a guess, and
        # their signup is still on the roster.
        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "could not be read" in content
        assert "not signed up" not in content

    async def test_sign_out_does_not_call_a_refused_read_an_absence(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._make_live_occurrence(store)
        fake_bot.guild = FakeGuild({42: "User 42"})
        real_get_event = store.get_event
        calls = {"count": 0}

        def refuse_the_removals_read(event_id: int) -> Any:
            # Only the read inside remove_signup fails; every read this view
            # makes afterwards succeeds, which is what made the old answer
            # indistinguishable from never having signed up. The first read
            # is the view's own check of who leads the event.
            calls["count"] += 1
            if calls["count"] == 3:
                raise SQLAlchemyError("boom")
            return real_get_event(event_id)

        store.get_event = (  # type: ignore[method-assign]
            refuse_the_removals_read
        )

        interaction = await self._sign_out(fake_bot, event, occurrence)

        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "could not be read" in content
        assert "not signed up" not in content

    async def test_sign_out_does_not_prompt_without_auto_signup(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._make_live_occurrence(store)

        interaction = await self._sign_out(fake_bot, event, occurrence)

        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert "Automatic sign-up" not in kwargs["content"]

    @pytest.mark.parametrize(
        "choice",
        [AutoSignupChoice.NO, AutoSignupChoice.NEVER_ASK],
    )
    async def test_sign_out_does_not_prompt_when_auto_signup_is_off(
        self,
        fake_bot: Any,
        store: EventStore,
        choice: AutoSignupChoice,
    ) -> None:
        # Both choices already leave automatic sign-up off, and NEVER_ASK is an
        # explicit request to stop being asked about this event.
        event, occurrence = self._make_live_occurrence(store)
        store.set_auto_signup(event.event_id, 42, choice, None, ())

        interaction = await self._sign_out(fake_bot, event, occurrence)

        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None

    async def test_sign_out_does_not_prompt_for_a_one_off_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A stored choice on a non-repeating event is inert: there is no next
        # occurrence to be signed up for.
        event, occurrence = self._make_live_occurrence(
            store,
            RepeatFrequency.NONE,
        )
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )

        interaction = await self._sign_out(fake_bot, event, occurrence)

        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None

    async def test_sign_out_does_not_prompt_a_member_who_was_not_signed_up(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._make_live_occurrence(store)
        store.remove_signup(occurrence.occurrence_id, 42)
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )

        interaction = await self._sign_out(fake_bot, event, occurrence)

        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert "not signed up" in kwargs["content"]

    async def test_disable_button_turns_auto_signup_off(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._make_live_occurrence(store)
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )
        view = DisableAutoSignupView(fake_bot, event, occurrence, 42)
        interaction = make_interaction(message=ephemeral_message())

        await view.disable_auto.callback(interaction)

        stored = store.get_auto_signup(event.event_id, 42)
        assert stored is not None
        assert stored.choice is AutoSignupChoice.NO
        content = interaction.response.edit_message.await_args.kwargs["content"]
        assert "Automatic sign-up is off" in content

    async def test_keep_button_promises_nothing_once_the_series_ends(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Declining writes nothing, but it does promise a next occurrence -
        # which a deletion has taken along with the setting itself.
        event, occurrence = self._make_live_occurrence(store)
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )
        view = DisableAutoSignupView(fake_bot, event, occurrence, 42)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.retire_event(event.event_id, [])
        interaction = make_interaction(message=ephemeral_message())

        await view.keep_auto.callback(interaction)

        content = interaction.response.edit_message.await_args.kwargs[
            "content"
        ]
        assert "no runs left" in content
        assert "next occurrence" not in content

    async def test_disable_button_skips_a_series_with_no_runs_left(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The prompt sat open until the run ended and the event was deleted,
        # which cleared the automatic sign-ups along with the runs to come.
        # Storing the choice would put a row back for a series that will not
        # sign anybody up again.
        event, occurrence = self._make_live_occurrence(store)
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )
        view = DisableAutoSignupView(fake_bot, event, occurrence, 42)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.retire_event(event.event_id, [])
        interaction = make_interaction(message=ephemeral_message())

        await view.disable_auto.callback(interaction)

        assert store.get_auto_signup(event.event_id, 42) is None
        content = interaction.response.edit_message.await_args.kwargs[
            "content"
        ]
        assert "no runs left" in content

    async def test_disable_button_withdraws_a_seat_seeded_meanwhile(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # This prompt can sit open until the scheduler seeds the next
        # occurrence, and the sign-out that opened it can seed one itself by
        # crossing this occurrence's end. Storing the choice alone would
        # confirm automatic sign-up is off while leaving the member seated.
        event, occurrence = self._make_live_occurrence(store)
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )
        following = store.create_occurrence(
            event.event_id,
            occurrence.start_time + timedelta(days=1),
        )
        store.add_signup(
            occurrence_id=following.occurrence_id,
            discord_user_id=42,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        view = DisableAutoSignupView(fake_bot, event, occurrence, 42)
        interaction = make_interaction(message=ephemeral_message())

        await view.disable_auto.callback(interaction)

        assert store.get_signup(following.occurrence_id, 42) is None
        content = interaction.response.edit_message.await_args.kwargs["content"]
        assert "Automatic sign-up is off" in content
        assert "taken off it too" in content

    async def test_disable_button_names_a_seat_it_will_not_withdraw(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._make_live_occurrence(store)
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )
        following = store.create_occurrence(
            event.event_id,
            occurrence.start_time + timedelta(days=1),
        )
        store.set_occurrence_message(following.occurrence_id, 1234, 556, 778)
        store.add_signup(
            occurrence_id=following.occurrence_id,
            discord_user_id=42,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        view = DisableAutoSignupView(fake_bot, event, occurrence, 42)
        interaction = make_interaction(message=ephemeral_message())

        await view.disable_auto.callback(interaction)

        assert store.get_signup(following.occurrence_id, 42) is not None
        content = interaction.response.edit_message.await_args.kwargs["content"]
        assert "still signed up for the next occurrence" in content

    async def test_keep_button_leaves_auto_signup_on(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._make_live_occurrence(store)
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )
        view = DisableAutoSignupView(fake_bot, event, occurrence, 42)
        interaction = make_interaction(message=ephemeral_message())

        await view.keep_auto.callback(interaction)

        stored = store.get_auto_signup(event.event_id, 42)
        assert stored is not None
        assert stored.choice is AutoSignupChoice.YES
        content = interaction.response.edit_message.await_args.kwargs["content"]
        assert "stays on" in content


class TestLeaderSignOut:
    def make_led_event(
        self,
        store: EventStore,
        *,
        repeat_frequency: RepeatFrequency = RepeatFrequency.NONE,
        start_time: datetime | None = None,
    ) -> Any:
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border skirmish",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=start_time if start_time is not None else FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=repeat_frequency,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=42,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        stored = store.get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        return event, stored

    def make_leader_interaction(self, *, role: bool = True) -> Any:
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,) if role else (),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def confirmed_sign_out(
        self,
        fake_bot: Any,
        event: Any,
        occurrence: Any,
        *,
        role: bool = True,
    ) -> Any:
        interaction = self.make_leader_interaction(role=role)
        await LeaderSignOutConfirmView(
            fake_bot,
            event,
            occurrence,
        ).sign_out.callback(interaction)
        return interaction

    async def test_removing_the_leader_asks_once_more(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_led_event(store)
        interaction = self.make_leader_interaction()

        await SignOutConfirmView(
            fake_bot,
            event,
            occurrence,
        ).remove_me.callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], LeaderSignOutConfirmView)
        assert kwargs["content"] == (
            "You are the leader of this event. Are you sure you want to sign "
            "out?"
        )

    async def test_the_mentee_choice_asks_the_leader_once_more_too(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_led_event(store)
        interaction = self.make_leader_interaction()

        await SignOutChoiceView(
            fake_bot,
            event,
            occurrence,
        ).sign_out_event.callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], LeaderSignOutConfirmView)

    async def test_a_member_made_leader_meanwhile_is_asked_too(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The confirmation was opened while 7 led the event, and an edit
        # handed it to 42 before 42 answered it.
        event, occurrence = self.make_led_event(store)
        snapshot = replace(event, leader_discord_id=7)
        interaction = self.make_leader_interaction()

        await SignOutConfirmView(
            fake_bot,
            snapshot,
            occurrence,
        ).remove_me.callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], LeaderSignOutConfirmView)

    async def test_a_leader_replaced_meanwhile_signs_out_directly(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_led_event(store)
        replaced = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=7,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        assert replaced.leader_discord_id == 7
        interaction = self.make_leader_interaction()

        await SignOutConfirmView(
            fake_bot,
            event,
            occurrence,
        ).remove_me.callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 42) is None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None

    async def test_an_unreadable_leader_check_removes_nobody(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_led_event(store)
        snapshot = replace(event, leader_discord_id=7)
        store.get_event = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )
        interaction = self.make_leader_interaction()

        await SignOutConfirmView(
            fake_bot,
            snapshot,
            occurrence,
        ).remove_me.callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        interaction.response.edit_message.assert_awaited_once_with(
            content=(
                "The event could not be read just now. Try again in a moment."
            ),
            view=None,
        )

    async def test_a_handover_logs_no_departures_it_did_not_make(
        self,
        fake_bot: Any,
        store: EventStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        event, _ = self.make_led_event(store)
        view = LeaderHandoverView(fake_bot, event.event_id)
        interaction = self.make_leader_interaction()
        candidate = SimpleNamespace(
            id=55,
            roles=[SimpleNamespace(id=EVENT_CREATE_ROLE_ID)],
        )

        console = await capture_console(
            capsys,
            "unused secret",
            view.pick(interaction, cast(Any, candidate)),
        )

        assert "<@55> is set as the new leader" in (
            preview_kwargs(interaction)["content"]
        )
        assert "departed_removed=False leader_handover=True" in console

    async def test_the_sign_out_and_handover_log_no_event_content(
        self,
        fake_bot: Any,
        store: EventStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        secret = str(EVENT_LOG_USER_ID)
        event, occurrence = self.make_led_event(store)
        event = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title="SECRET EVENT TITLE",
            description="SECRET EVENT DESCRIPTION",
            channel_id=event.channel_id,
            leader_discord_id=EVENT_LOG_USER_ID,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=EVENT_LOG_USER_ID,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        interaction = self.make_leader_interaction()
        interaction.user = SimpleNamespace(
            id=EVENT_LOG_USER_ID,
            roles=[SimpleNamespace(id=EVENT_CREATE_ROLE_ID)],
        )
        candidate = SimpleNamespace(
            id=55,
            roles=[SimpleNamespace(id=EVENT_CREATE_ROLE_ID)],
        )

        async def sign_out_and_hand_over() -> None:
            await SignOutConfirmView(
                fake_bot,
                event,
                occurrence,
            ).remove_me.callback(interaction)
            await LeaderSignOutConfirmView(
                fake_bot,
                event,
                occurrence,
            ).sign_out.callback(interaction)
            handover = interaction.edit_original_response.await_args.kwargs[
                "view"
            ]
            await handover.pick(interaction, cast(Any, candidate))

        console = await capture_console(
            capsys,
            secret,
            sign_out_and_hand_over(),
        )

        assert isinstance(preview_kwargs(interaction)["view"], EventEditConfirmView)
        assert "Asked the leader to confirm signing out" in console
        assert "Leader confirmed signing out of their own event" in console
        assert "Decided whether to offer a leader handover" in console
        assert "Opening the event editor for a leader handover" in console
        assert "leader_handover=True" in console
        assert "user_id=[REDACTED]" in console
        assert secret not in console
        assert "SECRET EVENT TITLE" not in console
        assert "SECRET EVENT DESCRIPTION" not in console

    async def test_keeping_the_signup_changes_nothing(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_led_event(store)
        interaction = self.make_leader_interaction()

        await LeaderSignOutConfirmView(
            fake_bot,
            event,
            occurrence,
        ).keep_me.callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 42) is not None
        interaction.response.edit_message.assert_awaited_once_with(
            content="You are still signed up for the event.",
            view=None,
        )

    async def test_signing_out_then_offers_a_new_leader(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_led_event(store)

        interaction = await self.confirmed_sign_out(
            fake_bot,
            event,
            occurrence,
        )

        assert store.get_signup(occurrence.occurrence_id, 42) is None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "You were removed from the event." in kwargs["content"]
        assert "hand it to somebody else" in kwargs["content"]
        view = kwargs["view"]
        assert isinstance(view, LeaderHandoverView)
        placeholders = [
            getattr(child, "placeholder", None) for child in view.children
        ]
        assert "(Optional) Set a new leader for the event" in placeholders
        # Signing out does not give the event away by itself.
        stored = store.get_event(event.event_id)
        assert stored is not None
        assert stored.leader_discord_id == 42

    async def test_no_handover_without_the_role_to_edit_events(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_led_event(store)

        interaction = await self.confirmed_sign_out(
            fake_bot,
            event,
            occurrence,
            role=False,
        )

        assert store.get_signup(occurrence.occurrence_id, 42) is None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert kwargs["content"] == "You were removed from the event."

    async def test_no_handover_once_the_event_has_started(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A running event's details are frozen, its leader among them.
        event, occurrence = self.make_led_event(
            store,
            start_time=datetime.now(UTC) - timedelta(minutes=10),
        )

        interaction = await self.confirmed_sign_out(
            fake_bot,
            event,
            occurrence,
        )

        assert store.get_signup(occurrence.occurrence_id, 42) is None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None

    async def test_the_handover_follows_the_auto_signup_question(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_led_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            None,
            (),
        )

        interaction = await self.confirmed_sign_out(
            fake_bot,
            event,
            occurrence,
        )

        prompt = interaction.edit_original_response.await_args.kwargs["view"]
        assert isinstance(prompt, DisableAutoSignupView)
        answer = self.make_leader_interaction()
        await prompt.disable_auto.callback(answer)

        kwargs = answer.response.edit_message.await_args.kwargs
        assert "Automatic sign-up is off" in kwargs["content"]
        assert isinstance(kwargs["view"], LeaderHandoverView)

        keep = self.make_leader_interaction()
        await prompt.keep_auto.callback(keep)
        kwargs = keep.response.edit_message.await_args.kwargs
        assert "Automatic sign-up stays on" in kwargs["content"]
        assert isinstance(kwargs["view"], LeaderHandoverView)

    async def test_a_member_signing_out_is_not_offered_the_auto_handover(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_led_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        prompt = DisableAutoSignupView(fake_bot, event, occurrence, 42)
        answer = self.make_leader_interaction()

        await prompt.keep_auto.callback(answer)

        assert answer.response.edit_message.await_args.kwargs["view"] is None

    async def test_picking_a_new_leader_opens_the_edit_preview(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = self.make_led_event(store)
        view = LeaderHandoverView(fake_bot, event.event_id)
        interaction = self.make_leader_interaction()
        candidate = SimpleNamespace(
            id=55,
            roles=[SimpleNamespace(id=EVENT_CREATE_ROLE_ID)],
        )

        await view.pick(interaction, cast(Any, candidate))

        preview = preview_kwargs(interaction)
        editor = preview["view"]
        assert isinstance(editor, EventEditConfirmView)
        assert editor._draft.leader_discord_id == 55
        assert editor._draft.editing_event_id == event.event_id
        assert "<@55> is set as the new leader" in preview["content"]
        # The click was answered before the editor opened, so it is not
        # deferred a second time.
        interaction.response.defer.assert_not_awaited()
        final = interaction.edit_original_response.await_args.kwargs
        assert "Save changes" in final["content"]
        # Nothing changes until the edit is saved.
        stored = store.get_event(event.event_id)
        assert stored is not None
        assert stored.leader_discord_id == 42

        await editor.save_changes.callback(self.make_leader_interaction())

        stored = store.get_event(event.event_id)
        assert stored is not None
        assert stored.leader_discord_id == 55

    async def test_a_store_failure_opening_the_editor_is_reported(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = self.make_led_event(store)
        view = LeaderHandoverView(fake_bot, event.event_id)
        store.get_event = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )
        interaction = self.make_leader_interaction()
        candidate = SimpleNamespace(
            id=55,
            roles=[SimpleNamespace(id=EVENT_CREATE_ROLE_ID)],
        )

        await view.pick(interaction, cast(Any, candidate))

        final = interaction.edit_original_response.await_args.kwargs
        assert "could not be opened for editing" in final["content"]
        assert final["view"] is None

    async def test_a_new_leader_needs_the_role_to_lead(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = self.make_led_event(store)
        view = LeaderHandoverView(fake_bot, event.event_id)
        interaction = self.make_leader_interaction()

        await view.pick(interaction, cast(Any, SimpleNamespace(id=55, roles=[])))

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "required role to lead events" in kwargs["content"]
        assert isinstance(kwargs["view"], LeaderHandoverView)
        interaction.followup.send.assert_not_awaited()

    async def test_the_leader_cannot_hand_the_event_to_themselves(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = self.make_led_event(store)
        view = LeaderHandoverView(fake_bot, event.event_id)
        interaction = self.make_leader_interaction()

        await view.pick(interaction, interaction.user)

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "already the leader" in kwargs["content"]
        interaction.followup.send.assert_not_awaited()

    async def test_a_handover_to_an_event_that_started_is_refused(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = self.make_led_event(
            store,
            start_time=datetime.now(UTC) - timedelta(minutes=10),
        )
        view = LeaderHandoverView(fake_bot, event.event_id)
        interaction = self.make_leader_interaction()
        candidate = SimpleNamespace(
            id=55,
            roles=[SimpleNamespace(id=EVENT_CREATE_ROLE_ID)],
        )

        await view.pick(interaction, cast(Any, candidate))

        assert "already started" in interaction.followup.send.await_args.args[0]
        final = interaction.edit_original_response.await_args.kwargs
        assert final["content"] == "The event was not handed over."

    async def test_keeping_the_event_ends_the_flow(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = self.make_led_event(store)
        interaction = self.make_leader_interaction()

        await LeaderHandoverView(fake_bot, event.event_id).keep.callback(
            interaction
        )

        interaction.response.edit_message.assert_awaited_once_with(
            content="You are still the leader of this event.",
            view=None,
        )


class TestAutoSignupPrompt:
    async def make_flow(
        self,
        fake_bot: Any,
        store: EventStore,
        user_id: int,
    ) -> SignupFlow:
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=datetime(2107, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(
            event.event_id,
            event.start_time,
        )
        occurrence = await post_occurrence(
            fake_bot,
            event,
            occurrence,
            datetime(2107, 1, 30, 10, 0, tzinfo=UTC),
        )
        flow = SignupFlow(fake_bot, event, occurrence, user_id)
        flow.role = EventRole.DPS
        return flow

    def make_flow_interaction(self) -> Any:
        interaction = make_interaction(message=ephemeral_message())
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def finalize_and_get_kwargs(
        self,
        flow: SignupFlow,
    ) -> dict[str, Any]:
        interaction = self.make_flow_interaction()
        await flow.finalize(interaction)
        interaction.edit_original_response.assert_awaited_once()
        await_args = interaction.edit_original_response.await_args
        assert await_args is not None
        return await_args.kwargs

    async def test_prompts_when_no_choice_is_stored(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = await self.make_flow(fake_bot, store, 21)

        kwargs = await self.finalize_and_get_kwargs(flow)

        assert "automatically" in kwargs["content"]
        assert isinstance(kwargs["view"], AutoSignupChoiceView)

    async def test_the_leader_is_signed_up_for_later_runs_without_asking(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Member 42 leads the event, which was posted before leaders were
        # signed up, so nothing about later runs is stored for them.
        flow = await self.make_flow(fake_bot, store, 42)
        flow.flex_roles = (EventRole.QUICKNESS_DPS,)

        kwargs = await self.finalize_and_get_kwargs(flow)

        assert kwargs["view"] is None
        assert "You lead this event" in kwargs["content"]
        assert "later runs automatically" in kwargs["content"]
        auto = store.get_auto_signup(flow.event.event_id, 42)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.YES
        assert auto.role is EventRole.DPS
        assert auto.flex_roles == (EventRole.QUICKNESS_DPS,)

    async def test_a_leader_who_turned_it_off_is_asked_like_anyone(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = await self.make_flow(fake_bot, store, 42)
        store.set_auto_signup(
            flow.event.event_id,
            42,
            AutoSignupChoice.NO,
            EventRole.DPS,
            (),
        )

        kwargs = await self.finalize_and_get_kwargs(flow)

        assert isinstance(kwargs["view"], AutoSignupChoiceView)
        auto = store.get_auto_signup(flow.event.event_id, 42)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.NO

    async def test_a_store_refusing_the_leader_falls_back_to_asking(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = await self.make_flow(fake_bot, store, 42)
        store.set_auto_signup = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )

        kwargs = await self.finalize_and_get_kwargs(flow)

        # The seat is committed, so the member still hears about it.
        assert isinstance(kwargs["view"], AutoSignupChoiceView)
        assert store.get_signup(flow.occurrence.occurrence_id, 42) is not None

    async def test_the_settings_panel_shows_the_leader_signed_up(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The leader signed up by hand before leaders were signed up for
        # later runs, so the panel fills that in rather than saying
        # "disabled" about a sign-up the next run is going to make.
        flow = await self.make_flow(fake_bot, store, 42)
        store.add_signup(
            occurrence_id=flow.occurrence.occurrence_id,
            discord_user_id=42,
            role=EventRole.QUICKNESS_DPS,
            assigned_role=EventRole.QUICKNESS_DPS,
            flex_roles=(),
            waitlisted=False,
        )
        interaction = make_interaction()
        interaction.client = fake_bot

        await EventSettingsButton(flow.occurrence.occurrence_id).callback(
            interaction
        )

        content = interaction.response.send_message.await_args.args[0]
        assert "Automatic sign-up for this event: **enabled**" in content
        auto = store.get_auto_signup(flow.event.event_id, 42)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.YES
        assert auto.role is EventRole.QUICKNESS_DPS

    async def test_the_settings_panel_fills_in_nothing_for_a_member(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = await self.make_flow(fake_bot, store, 21)
        store.add_signup(
            occurrence_id=flow.occurrence.occurrence_id,
            discord_user_id=21,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        interaction = make_interaction()
        interaction.user = SimpleNamespace(id=21, roles=[])
        interaction.client = fake_bot

        await EventSettingsButton(flow.occurrence.occurrence_id).callback(
            interaction
        )

        content = interaction.response.send_message.await_args.args[0]
        assert "Automatic sign-up for this event: **disabled**" in content
        assert store.get_auto_signup(flow.event.event_id, 21) is None

    async def test_finalize_normalizes_a_role_against_a_changed_category(
        self,
        fake_bot: Any,
        store: EventStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        flow = await self.make_flow(fake_bot, store, 21)
        flow.role = EventRole.QUICKNESS_HEAL
        event = flow.event
        store.update_event(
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
        secret = "Normalized signup roles after"
        root_logger = logging.getLogger()
        app_logger = logging.getLogger("gw2bot")
        previous_handlers = list(root_logger.handlers)
        previous_root_level = root_logger.level
        previous_app_level = app_logger.level
        try:
            configure_logging(True, SecretRegistry((secret,)))

            await self.finalize_and_get_kwargs(flow)

            console = capsys.readouterr().err
        finally:
            for handler in list(root_logger.handlers):
                root_logger.removeHandler(handler)
                handler.close()
            for handler in previous_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(previous_root_level)
            app_logger.setLevel(previous_app_level)

        signup = store.get_signup(flow.occurrence.occurrence_id, 21)
        assert signup is not None
        assert not signup.waitlisted
        assert signup.role is EventRole.DPS
        assert signup.assigned_role is EventRole.DPS
        assert flow.event.category is EventCategory.DUNGEON
        assert "[REDACTED]" in console
        assert secret not in console

    async def test_the_prompt_offers_what_the_seating_actually_stored(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = await self.make_flow(fake_bot, store, 21)
        flow.role = EventRole.QUICKNESS_DPS
        # Somebody is on the roster, so the seating's membership check makes
        # a lookup to be interrupted.
        store.add_signup(
            occurrence_id=flow.occurrence.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        event = flow.event
        guild = FakeGuild({11: "User 11", 21: "User 21"})
        real_fetch = guild.fetch_member

        async def change_the_category(user_id: int) -> Any:
            # A leader saves the event as a headcount category while the
            # seating's lookups are in flight, after this flow has already
            # normalised the picked role against the old one.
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
        fake_bot.guild = guild
        interaction = self.make_flow_interaction()

        await flow.finalize(interaction)

        seated = store.get_signup(flow.occurrence.occurrence_id, 21)
        assert seated is not None
        assert seated.role is None
        await_args = interaction.edit_original_response.await_args
        assert await_args is not None
        view = await_args.kwargs["view"]
        assert isinstance(view, AutoSignupChoiceView)
        await view.auto_yes.callback(self.make_flow_interaction())

        # The prompt writes the flow's own fields, so a role the event can
        # no longer seat would be seeded into every future run of the
        # series - the seating having just dropped it from this one.
        auto = store.get_auto_signup(event.event_id, 21)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.YES
        assert auto.role is None
        assert auto.flex_roles == ()

    async def test_a_retired_run_stores_no_automatic_signup(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The prompt sits open after the seat is taken, so a commander can
        # delete the event before it is answered. Deletion keeps the event
        # row when it has finished runs to show, so the event still being
        # there says nothing about whether this choice has a run to serve.
        flow = await self.make_flow(fake_bot, store, 21)
        store.retire_event(
            flow.event.event_id,
            [flow.occurrence.occurrence_id],
        )
        interaction = self.make_flow_interaction()

        await AutoSignupChoiceView(flow).auto_yes.callback(interaction)

        assert store.get_auto_signup(flow.event.event_id, 21) is None
        content = interaction.response.edit_message.await_args.kwargs[
            "content"
        ]
        assert "no runs left" in content

    async def test_prompts_again_after_a_plain_no(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = await self.make_flow(fake_bot, store, 21)
        store.set_auto_signup(
            flow.event.event_id,
            21,
            AutoSignupChoice.NO,
            None,
            (),
        )

        kwargs = await self.finalize_and_get_kwargs(flow)

        assert "automatically" in kwargs["content"]
        assert isinstance(kwargs["view"], AutoSignupChoiceView)

    async def test_never_ask_again_suppresses_the_prompt(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = await self.make_flow(fake_bot, store, 21)
        store.set_auto_signup(
            flow.event.event_id,
            21,
            AutoSignupChoice.NEVER_ASK,
            None,
            (),
        )

        kwargs = await self.finalize_and_get_kwargs(flow)

        assert "automatically" not in kwargs["content"]
        assert kwargs["view"] is None

    async def test_yes_suppresses_the_prompt(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = await self.make_flow(fake_bot, store, 21)
        store.set_auto_signup(
            flow.event.event_id,
            21,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        kwargs = await self.finalize_and_get_kwargs(flow)

        assert "automatically" not in kwargs["content"]
        assert kwargs["view"] is None


class TestRememberedRolesPerEvent:
    # Remembered roles are scoped to one event, so a memory earned on one
    # event neither seats nor silences the member on any other.

    def make_role_event(
        self,
        store: EventStore,
        title: str,
        *,
        repeat_frequency: RepeatFrequency = RepeatFrequency.DAILY,
    ) -> Any:
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title=title,
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=repeat_frequency,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        return event, occurrence

    def make_flow_interaction(self) -> Any:
        interaction = make_interaction(message=ephemeral_message())
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def test_an_unfamiliar_event_asks_for_roles(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        remembered, _ = self.make_role_event(store, "Remembered")
        _, fresh = self.make_role_event(store, "Never joined")
        store.set_signup_preference(
            remembered.event_id,
            42,
            EventRole.ALACRITY_HEAL,
            (),
            PreferenceMode.REMEMBER,
        )
        interaction = make_interaction()

        await start_signup_flow(
            fake_bot,
            interaction,
            fresh.occurrence_id,
        )

        await_args = interaction.response.send_message.await_args
        assert await_args is not None
        assert "Pick your role" in await_args.args[0]
        assert isinstance(await_args.kwargs["view"], RolePickView)
        # Nothing was seated: the flow is waiting on the role pickers.
        assert store.get_signup(fresh.occurrence_id, 42) is None

    async def test_remembered_roles_still_seat_their_own_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_role_event(store, "Remembered")
        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.ALACRITY_HEAL,
            (EventRole.DPS,),
            PreferenceMode.REMEMBER,
        )
        interaction = make_interaction()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.edit_original_response = AsyncMock()

        await start_signup_flow(
            fake_bot,
            interaction,
            occurrence.occurrence_id,
        )

        interaction.response.send_message.assert_not_awaited()
        signup = store.get_signup(occurrence.occurrence_id, 42)
        assert signup is not None
        assert signup.role is EventRole.ALACRITY_HEAL
        assert signup.flex_roles == (EventRole.DPS,)

    async def test_invalid_remembered_role_is_normalized_after_category_change(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_role_event(store, "Changed category")
        event = store.update_event(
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
        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.ALACRITY_HEAL,
            (),
            PreferenceMode.REMEMBER,
        )
        interaction = self.make_flow_interaction()

        await start_signup_flow(fake_bot, interaction, occurrence.occurrence_id)

        signup = store.get_signup(occurrence.occurrence_id, 42)
        assert signup is not None
        assert not signup.waitlisted
        assert signup.role is EventRole.DPS
        assert signup.assigned_role is EventRole.DPS
        preference = store.get_signup_preference(event.event_id, 42)
        assert preference is not None
        assert preference.role is EventRole.DPS
        assert preference.flex_roles == ()

    async def test_remembering_stores_the_choice_against_one_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_role_event(store, "Remembered")
        other, _ = self.make_role_event(store, "Never joined")
        flow = SignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.QUICKNESS_DPS

        await RememberChoiceView(flow).remember_yes.callback(
            self.make_flow_interaction()
        )

        preference = store.get_signup_preference(event.event_id, 42)
        assert preference is not None
        assert preference.mode is PreferenceMode.REMEMBER
        assert preference.role is EventRole.QUICKNESS_DPS
        assert store.get_signup_preference(other.event_id, 42) is None

    async def test_a_retired_run_remembers_nothing(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The remember prompt can sit open until it times out, and deleting
        # the event drops the memories it had. Keeping the event row for the
        # runs it has finished must not let a late answer put one back.
        event, occurrence = self.make_role_event(store, "Retired")
        finished = store.create_occurrence(
            event.event_id,
            datetime.now(UTC) - timedelta(days=1),
        )
        store.set_occurrence_message(finished.occurrence_id, 1234, 556, 778)
        store.set_occurrence_status(finished.occurrence_id, EventStatus.OVER)
        flow = SignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.QUICKNESS_DPS
        store.retire_event(event.event_id, [occurrence.occurrence_id])

        await RememberChoiceView(flow).remember_yes.callback(
            self.make_flow_interaction()
        )

        assert store.get_signup_preference(event.event_id, 42) is None
        # The event row is still there for its finished run, so the write was
        # stopped by the run being gone rather than by the store's own guard
        # against an event that has been removed outright.
        assert store.get_event(event.event_id) is not None

    async def test_a_kept_run_remembers_nothing_either(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The prompt was opened moments before this run ended, and the event
        # was deleted after the end: retirement keeps the run, so its being
        # there says nothing. What decides is whether the series has a run
        # left for the memory to serve.
        event, occurrence = self.make_role_event(store, "Kept")
        store.set_occurrence_start_time(
            occurrence.occurrence_id,
            datetime.now(UTC) - timedelta(hours=3),
        )
        answered = store.get_occurrence(occurrence.occurrence_id)
        assert answered is not None
        flow = SignupFlow(fake_bot, event, answered, 42)
        flow.role = EventRole.QUICKNESS_DPS
        store.retire_event(event.event_id, [])

        await RememberChoiceView(flow).remember_yes.callback(
            self.make_flow_interaction()
        )

        assert store.get_signup_preference(event.event_id, 42) is None
        # The run the prompt belongs to is still there; the series is what
        # ended.
        assert store.get_occurrence(occurrence.occurrence_id) is not None

    async def test_never_ask_again_covers_only_its_own_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_role_event(store, "Quietened")
        other, fresh = self.make_role_event(store, "Never joined")
        flow = SignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.DPS
        await RememberChoiceView(flow).remember_never.callback(
            self.make_flow_interaction()
        )

        quietened = store.get_signup_preference(event.event_id, 42)
        assert quietened is not None
        assert quietened.mode is PreferenceMode.NEVER_ASK

        # The other event has never asked, so it asks now.
        interaction = make_interaction()
        await start_signup_flow(
            fake_bot,
            interaction,
            fresh.occurrence_id,
        )
        await_args = interaction.response.send_message.await_args
        assert await_args is not None
        assert isinstance(await_args.kwargs["view"], RolePickView)
        assert store.get_signup_preference(other.event_id, 42) is None

    async def test_a_one_off_event_never_asks_to_remember(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_role_event(
            store,
            "One-off",
            repeat_frequency=RepeatFrequency.NONE,
        )
        flow = SignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.DPS
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        # There is no second occurrence for a memory to serve, so the flow
        # signs the member up instead of asking - as automatic sign-up does.
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert store.get_signup(occurrence.occurrence_id, 42) is not None

    async def test_a_memory_left_by_a_dropped_repeat_is_inert(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A leader can turn a repeat off, leaving memories behind that the
        # settings panel no longer offers to reset. Those must stop seating
        # people rather than silently outliving the repeat.
        event, occurrence = self.make_role_event(
            store,
            "No longer repeating",
            repeat_frequency=RepeatFrequency.NONE,
        )
        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.ALACRITY_HEAL,
            (),
            PreferenceMode.REMEMBER,
        )
        interaction = make_interaction()

        await start_signup_flow(
            fake_bot,
            interaction,
            occurrence.occurrence_id,
        )

        await_args = interaction.response.send_message.await_args
        assert await_args is not None
        assert isinstance(await_args.kwargs["view"], RolePickView)
        assert store.get_signup(occurrence.occurrence_id, 42) is None

    def test_a_one_off_event_offers_no_role_memory_settings(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_role_event(
            store,
            "One-off",
            repeat_frequency=RepeatFrequency.NONE,
        )
        view = SignupSettingsView(fake_bot, event, occurrence, 42)
        labels = [
            item.label
            for item in view.children
            if isinstance(item, discord.ui.Button)
        ]

        assert "Reset role memory for this event" not in labels
        description = _describe_signup_settings(fake_bot, event, 42)
        assert "does not repeat" in description
        assert "role memory" in description
        assert "ask every time" not in description

    async def test_editing_a_one_off_signup_skips_the_memory_prompt(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_role_event(
            store,
            "One-off",
            repeat_frequency=RepeatFrequency.NONE,
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=42,
            role=EventRole.QUICKNESS_DPS,
            assigned_role=EventRole.QUICKNESS_DPS,
            flex_roles=(),
            waitlisted=False,
        )
        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.QUICKNESS_DPS,
            (),
            PreferenceMode.REMEMBER,
        )
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.ALACRITY_DPS
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "remembered roles" not in kwargs["content"]
        assert kwargs["view"] is None


class TestEditSignupFlow:
    def make_signed_up_event(
        self,
        store: EventStore,
        *,
        user_id: int = 42,
        role: EventRole = EventRole.QUICKNESS_DPS,
        flex_roles: tuple[EventRole, ...] = (),
        repeat_frequency: RepeatFrequency = RepeatFrequency.NONE,
    ) -> Any:
        event, occurrence = make_posted_edit_event(
            store,
            repeat_frequency=repeat_frequency,
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=user_id,
            role=role,
            assigned_role=role,
            flex_roles=flex_roles,
            waitlisted=False,
        )
        return event, occurrence

    def settings_buttons(
        self,
        view: SignupSettingsView,
    ) -> dict[str, discord.ui.Button[Any]]:
        return {
            item.label: item
            for item in view.children
            if isinstance(item, discord.ui.Button) and item.label is not None
        }

    def make_flow_interaction(self) -> Any:
        interaction = make_interaction(message=ephemeral_message())
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.edit_original_response = AsyncMock()
        return interaction

    def test_settings_offer_edit_only_when_signed_up(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)

        without_signup = SignupSettingsView(fake_bot, event, occurrence, 42)
        assert "Edit my signup" not in self.settings_buttons(without_signup)

        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=42,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        with_signup = SignupSettingsView(fake_bot, event, occurrence, 42)
        assert "Edit my signup" in self.settings_buttons(with_signup)

    def test_settings_never_offer_edit_for_role_less_events(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border brawl",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=42,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )

        view = SignupSettingsView(fake_bot, event, occurrence, 42)

        # A role-less roster has nothing to edit.
        assert "Edit my signup" not in self.settings_buttons(view)

    def test_a_retired_series_offers_no_sign_up_settings(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The ⚙️ button lives on every post, and deleting an event keeps
        # the posts of the runs it has finished. Those settings only ever feed
        # a run still to come, so a panel opened from one of them offers none
        # and says why.
        event, finished, upcoming = make_event_with_history(store)
        assert upcoming is not None
        store.retire_event(event.event_id, [upcoming.occurrence_id])
        stored = store.get_occurrence(finished.occurrence_id)
        assert stored is not None

        view = SignupSettingsView(fake_bot, event, stored, 42)

        buttons = self.settings_buttons(view)
        assert "Enable auto sign-up" not in buttons
        assert "Disable auto sign-up" not in buttons
        assert "Reset role memory for this event" not in buttons
        description = _describe_signup_settings(fake_bot, event, 42)
        assert "no runs left" in description

    async def test_a_retired_series_stores_no_setting_from_an_open_panel(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The panel was opened while the series was still running, so it
        # carries the controls; the deletion lands before the member clicks.
        event, finished, upcoming = make_event_with_history(store)
        assert upcoming is not None
        store.add_signup(
            occurrence_id=upcoming.occurrence_id,
            discord_user_id=42,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        stored = store.get_occurrence(upcoming.occurrence_id)
        assert stored is not None
        view = SignupSettingsView(fake_bot, event, stored, 42)
        button = self.settings_buttons(view)["Enable auto sign-up"]
        store.retire_event(event.event_id, [upcoming.occurrence_id])
        interaction = make_interaction(message=ephemeral_message())

        await button.callback(interaction)

        assert store.get_auto_signup(event.event_id, 42) is None
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "no runs left" in kwargs["content"]
        assert kwargs["view"] is None

    async def test_edit_button_opens_the_role_picker(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(store)
        view = SignupSettingsView(fake_bot, event, occurrence, 42)
        button = self.settings_buttons(view)["Edit my signup"]
        interaction = make_interaction(message=ephemeral_message())

        await button.callback(interaction)

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "Pick your new role" in kwargs["content"]
        assert isinstance(kwargs["view"], RolePickView)

    async def test_edit_button_reports_a_signed_out_member(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(store)
        view = SignupSettingsView(fake_bot, event, occurrence, 42)
        # The settings message sat open while the member signed out.
        store.remove_signup(occurrence.occurrence_id, 42)
        button = self.settings_buttons(view)["Edit my signup"]
        interaction = make_interaction(message=ephemeral_message())

        await button.callback(interaction)

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "no longer signed up" in kwargs["content"]
        assert kwargs["view"] is None

    async def test_edit_flow_applies_without_extra_prompts(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(store)
        original = store.get_signup(occurrence.occurrence_id, 42)
        assert original is not None
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.ALACRITY_DPS
        flow.flex_roles = (EventRole.DPS,)
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        # Straight to applying: no remember-my-roles or auto-signup prompts.
        first = interaction.response.edit_message.await_args
        assert first is not None
        assert "Updating your signup" in first.kwargs["content"]
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "Your signup was updated" in kwargs["content"]
        assert kwargs["view"] is None
        updated = store.get_signup(occurrence.occurrence_id, 42)
        assert updated is not None
        assert updated.role is EventRole.ALACRITY_DPS
        assert updated.flex_roles == (EventRole.DPS,)
        assert updated.assigned_role is EventRole.ALACRITY_DPS
        assert not updated.waitlisted
        assert updated.signed_up_at == original.signed_up_at

    async def test_edit_says_when_the_automatic_signup_kept_old_roles(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(
            store,
            role=EventRole.DPS,
            repeat_frequency=RepeatFrequency.WEEKLY,
        )
        store.set_auto_signup(
            event.event_id,
            42,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise SQLAlchemyError("boom")

        store.set_auto_signup = refuse  # type: ignore[method-assign]
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.ALACRITY_DPS
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        # The edit applied, so the member is told that and not that it
        # failed - along with the one thing they have to put right, since
        # next week's roster is seeded from that snapshot.
        updated = store.get_signup(occurrence.occurrence_id, 42)
        assert updated is not None
        assert updated.role is EventRole.ALACRITY_DPS
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "Your signup was updated" in kwargs["content"]
        assert "still holds your previous roles" in kwargs["content"]

    async def test_edit_normalizes_a_stale_role_after_category_change(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(
            store,
            role=EventRole.DPS,
        )
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.QUICKNESS_HEAL
        store.update_event(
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
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        updated = store.get_signup(occurrence.occurrence_id, 42)
        assert updated is not None
        assert updated.role is EventRole.DPS
        assert updated.assigned_role is EventRole.DPS
        assert not updated.waitlisted
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "waitlist" not in kwargs["content"]

    async def test_edit_that_would_waitlist_confirms_then_applies(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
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
            discord_user_id=42,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.QUICKNESS_HEAL
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "waitlist" in kwargs["content"]
        confirm = kwargs["view"]
        assert isinstance(confirm, EditWaitlistConfirmView)
        # Nothing is applied until the member consents.
        pending = store.get_signup(occurrence.occurrence_id, 42)
        assert pending is not None
        assert pending.role is EventRole.DPS
        assert not pending.waitlisted

        second = self.make_flow_interaction()
        await confirm.apply_anyway.callback(second)

        moved = store.get_signup(occurrence.occurrence_id, 42)
        assert moved is not None
        assert moved.waitlisted
        assert moved.role is EventRole.QUICKNESS_HEAL
        assert moved.assigned_role is None
        summary = second.edit_original_response.await_args.kwargs
        assert "waitlist" in summary["content"]

    def test_edit_flow_labels_ignore_the_editors_own_seat(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(
            store,
            role=EventRole.QUICKNESS_HEAL,
        )

        # For anyone else, the seated healer makes both heal roles read full.
        other = SignupFlow(fake_bot, event, occurrence, 99)
        other_labels = {
            option.value: option.label
            for option in RolePickSelect(other).options
        }
        assert (
            other_labels[EventRole.ALACRITY_HEAL.value]
            == "Alacrity Heal (full)"
        )

        # The editor is re-picking their own seat, so it must not count
        # against them: every heal role is freely selectable.
        editing = EditSignupFlow(fake_bot, event, occurrence, 42)
        edit_labels = {
            option.value: option.label
            for option in RolePickSelect(editing).options
        }
        assert edit_labels[EventRole.ALACRITY_HEAL.value] == "Alacrity Heal"
        assert edit_labels[EventRole.QUICKNESS_HEAL.value] == "Quickness Heal"

    async def test_edit_button_blocks_when_out_of_tokens(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(store)
        store.set_signup_edit_tokens(
            occurrence.occurrence_id,
            42,
            0.0,
            datetime.now(UTC),
        )
        view = SignupSettingsView(fake_bot, event, occurrence, 42)
        button = self.settings_buttons(view)["Edit my signup"]
        interaction = make_interaction(message=ephemeral_message())

        await button.callback(interaction)

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "used all your signup edits" in kwargs["content"]
        assert kwargs["view"] is None

    async def test_edit_offers_to_update_remembered_roles(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.QUICKNESS_DPS,
            (),
            PreferenceMode.REMEMBER,
        )
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.ALACRITY_DPS
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "remembered roles" in kwargs["content"]
        prompt = kwargs["view"]
        assert isinstance(prompt, UpdateRememberedRolesView)

        second = make_interaction(message=ephemeral_message())
        await prompt.update.callback(second)

        preference = store.get_signup_preference(event.event_id, 42)
        assert preference is not None
        assert preference.mode is PreferenceMode.REMEMBER
        assert preference.role is EventRole.ALACRITY_DPS
        assert (
            "updated"
            in second.response.edit_message.await_args.kwargs["content"]
        )

    async def test_the_remembered_prompt_offers_what_the_edit_stored(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(
            store,
            role=EventRole.DPS,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.QUICKNESS_DPS,
            (),
            PreferenceMode.REMEMBER,
        )
        guild = FakeGuild({42: "User 42"})
        real_fetch = guild.fetch_member

        async def change_the_category(user_id: int) -> Any:
            # A leader saves the event as a dungeon while the edit's
            # membership lookups are in flight, after this flow has already
            # normalised the picked role against the old category.
            store.update_event(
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
            return await real_fetch(user_id)

        guild.fetch_member = change_the_category  # type: ignore[method-assign]
        fake_bot.guild = guild
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.QUICKNESS_HEAL
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        edited = store.get_signup(occurrence.occurrence_id, 42)
        assert edited is not None
        assert edited.role is EventRole.DPS
        await_args = interaction.edit_original_response.await_args
        assert await_args is not None
        prompt = await_args.kwargs["view"]
        assert isinstance(prompt, UpdateRememberedRolesView)
        await prompt.update.callback(
            make_interaction(message=ephemeral_message())
        )

        # The prompt writes the flow's own fields, so remembering the role
        # the dungeon cannot seat would hand it straight back to the
        # member's next sign-up for this event.
        preference = store.get_signup_preference(event.event_id, 42)
        assert preference is not None
        assert preference.role is EventRole.DPS
        assert preference.flex_roles == ()

    async def test_keeping_old_roles_reports_a_series_that_ended(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # "Left unchanged" would describe roles the deletion already cleared.
        event, occurrence = self.make_signed_up_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.QUICKNESS_DPS,
            (),
            PreferenceMode.REMEMBER,
        )
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.ALACRITY_DPS
        prompt = UpdateRememberedRolesView(flow)
        store.retire_event(event.event_id, [])
        interaction = make_interaction(message=ephemeral_message())

        await prompt.keep.callback(interaction)

        content = interaction.response.edit_message.await_args.kwargs[
            "content"
        ]
        assert "no runs left" in content
        assert "left unchanged" not in content

    async def test_remembered_roles_skip_a_series_with_no_runs_left(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # This prompt follows a signup edit and can sit open just as the ones
        # below a fresh signup do, so it needs the same guard: a memory saved
        # after the event was deleted would put back what the deletion
        # cleared.
        event, occurrence = self.make_signed_up_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.ALACRITY_DPS
        prompt = UpdateRememberedRolesView(flow)
        store.retire_event(event.event_id, [])
        interaction = make_interaction(message=ephemeral_message())

        await prompt.update.callback(interaction)

        assert store.get_signup_preference(event.event_id, 42) is None
        content = interaction.response.edit_message.await_args.kwargs[
            "content"
        ]
        assert "no runs left" in content

    async def test_remembered_roles_can_be_kept_as_they_were(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.QUICKNESS_DPS,
            (),
            PreferenceMode.REMEMBER,
        )
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.ALACRITY_DPS
        interaction = self.make_flow_interaction()
        await flow.continue_after_roles(interaction)
        prompt = interaction.edit_original_response.await_args.kwargs["view"]
        assert isinstance(prompt, UpdateRememberedRolesView)

        second = make_interaction(message=ephemeral_message())
        await prompt.keep.callback(second)

        preference = store.get_signup_preference(event.event_id, 42)
        assert preference is not None
        assert preference.role is EventRole.QUICKNESS_DPS
        assert (
            "left unchanged"
            in second.response.edit_message.await_args.kwargs["content"]
        )

    async def test_no_remember_prompt_when_the_selection_matches(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        store.set_signup_preference(
            event.event_id,
            42,
            EventRole.ALACRITY_DPS,
            (EventRole.DPS,),
            PreferenceMode.REMEMBER,
        )
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.ALACRITY_DPS
        flow.flex_roles = (EventRole.DPS,)
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        # The memory already matches the new selection; asking would be
        # noise.
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None

    async def test_keep_button_leaves_the_signup_unchanged(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(
            store,
            role=EventRole.DPS,
        )
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.QUICKNESS_DPS
        confirm = EditWaitlistConfirmView(flow)
        interaction = make_interaction(message=ephemeral_message())

        await confirm.keep.callback(interaction)

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "left unchanged" in kwargs["content"]
        untouched = store.get_signup(occurrence.occurrence_id, 42)
        assert untouched is not None
        assert untouched.role is EventRole.DPS
        assert not untouched.waitlisted

    async def test_apply_reloads_event_state_before_applying(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(store)
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.DPS
        # Simulate a leader changing the category while the flow sat open: the
        # flow still holds the pre-change event, which is now a role-less WvW.
        # If apply used that stale copy it would reject with "no roles to
        # edit"; reloading by id sees the live Fractal event and applies.
        flow.event = replace(event, category=EventCategory.WVW)
        interaction = self.make_flow_interaction()

        await flow.apply(interaction, allow_waitlist=False)

        updated = store.get_signup(occurrence.occurrence_id, 42)
        assert updated is not None
        assert updated.role is EventRole.DPS
        assert updated.assigned_role is EventRole.DPS

    async def test_apply_reports_when_the_occurrence_is_gone(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_signed_up_event(store)
        flow = EditSignupFlow(fake_bot, event, occurrence, 42)
        flow.role = EventRole.DPS
        # The occurrence the flow was opened against no longer exists at apply
        # time (deleted, or the id never resolves after a series change).
        flow.occurrence = replace(occurrence, occurrence_id=999_999)
        interaction = self.make_flow_interaction()

        await flow.apply(interaction, allow_waitlist=False)

        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "no longer exists" in kwargs["content"]
        assert kwargs["view"] is None


class TestSignupViews:
    def test_build_signup_view_is_persistent(self) -> None:
        view = build_signup_view(9)

        assert view.timeout is None
        assert len(view.children) == 3

    def test_signup_button_round_trips_through_custom_id(self) -> None:
        button = EventSignUpButton(9)

        assert button.occurrence_id == 9
        assert button.item.custom_id == "gw2bot:event-signup:9"
        assert button.template.match("gw2bot:event-signup:9") is not None

    def test_signup_summary_describes_flex_fallback(self) -> None:
        summary = _signup_summary(
            SimpleNamespace(
                waitlisted=False,
                assigned_role=EventRole.ALACRITY_DPS,
                role=EventRole.QUICKNESS_DPS,
            )  # type: ignore[arg-type]
        )

        assert "Alacrity DPS" in summary
        assert "flex" in summary

    def test_signup_summary_describes_waitlisting(self) -> None:
        summary = _signup_summary(
            SimpleNamespace(
                waitlisted=True,
                assigned_role=None,
                role=EventRole.DPS,
            )  # type: ignore[arg-type]
        )

        assert "waitlist" in summary
        # An open seat can be held for a boon the picked role cannot bring,
        # so a role-based waitlisting does not claim the event is full.
        assert "held for the boons" in summary

    def test_headcount_signup_summary_says_the_event_is_full(self) -> None:
        summary = _signup_summary(
            SimpleNamespace(
                waitlisted=True,
                assigned_role=None,
                role=None,
            )  # type: ignore[arg-type]
        )

        assert "currently full" in summary
        assert "waitlist" in summary


FAR_FUTURE = datetime(2107, 1, 30, 20, 0, tzinfo=UTC)


def make_edit_event(
    store: EventStore,
    channel_id: int = 1234,
    *,
    repeat_frequency: RepeatFrequency = RepeatFrequency.NONE,
    ping_role_ids: tuple[int, ...] = (),
    requirements: str = "",
    mentee_enabled: bool = False,
) -> Any:
    return store.create_event(
        category=EventCategory.FRACTAL,
        title="Original Title",
        description="Original description.",
        channel_id=channel_id,
        leader_discord_id=42,
        start_time=FAR_FUTURE,
        duration_minutes=90,
        repeat_frequency=repeat_frequency,
        repeat_days=(),
        ping_role_ids=ping_role_ids,
        requirements=requirements,
        mentee_enabled=mentee_enabled,
    )


def make_posted_edit_event(
    store: EventStore,
    channel_id: int = 1234,
    *,
    repeat_frequency: RepeatFrequency = RepeatFrequency.NONE,
    ping_role_ids: tuple[int, ...] = (),
    requirements: str = "",
    mentee_enabled: bool = False,
) -> Any:
    event = make_edit_event(
        store,
        channel_id,
        repeat_frequency=repeat_frequency,
        ping_role_ids=ping_role_ids,
        requirements=requirements,
        mentee_enabled=mentee_enabled,
    )
    occurrence = store.create_occurrence(event.event_id, event.start_time)
    store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
    return event, occurrence


def make_ongoing_edit_event(store: EventStore) -> Any:
    # A recurring event that started ten minutes ago and is still running.
    started = datetime.now(UTC) - timedelta(minutes=10)
    event = store.create_event(
        category=EventCategory.FRACTAL,
        title="Ongoing Title",
        description="Original description.",
        channel_id=1234,
        leader_discord_id=42,
        start_time=started,
        duration_minutes=90,
        repeat_frequency=RepeatFrequency.DAILY,
        repeat_days=(),
    )
    occurrence = store.create_occurrence(event.event_id, started)
    store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
    store.set_occurrence_status(occurrence.occurrence_id, EventStatus.ONGOING)
    return event, occurrence


# A recurring series whose live occurrence (SERIES_WEEK4) has advanced past the
# series origin (SERIES_ORIGIN), reproducing the divergence that caused the
# spurious-reschedule bug.
SERIES_ORIGIN = datetime(2107, 1, 6, 20, 0, tzinfo=UTC)
SERIES_WEEK4 = datetime(2107, 1, 27, 20, 0, tzinfo=UTC)


def make_event_with_history(
    store: EventStore,
    *,
    finished_status: EventStatus = EventStatus.OVER,
    upcoming: bool = True,
) -> Any:
    """A weekly series with last week's run behind it and this week's ahead.

    Built on the real clock rather than the far-future constants above,
    because deletion judges a run finished against ``datetime.now``.
    """
    now = datetime.now(UTC)
    finished_start = now - timedelta(days=7)
    event = store.create_event(
        category=EventCategory.FRACTAL,
        title="Weekly clear",
        description="Bring food.",
        channel_id=1234,
        leader_discord_id=42,
        start_time=finished_start,
        duration_minutes=90,
        repeat_frequency=RepeatFrequency.WEEKLY,
        repeat_days=(),
    )
    finished = store.create_occurrence(event.event_id, finished_start)
    store.set_occurrence_message(finished.occurrence_id, 1234, 555, 777)
    if finished_status is not EventStatus.OPEN:
        store.set_occurrence_status(finished.occurrence_id, finished_status)
    ahead = None
    if upcoming:
        ahead = store.create_occurrence(
            event.event_id,
            now + timedelta(days=1),
        )
        store.set_occurrence_message(ahead.occurrence_id, 1234, 556, 778)
    return event, finished, ahead


def make_advanced_recurring_event(
    store: EventStore,
    channel_id: int = 1234,
    *,
    posted: bool = True,
) -> Any:
    event = store.create_event(
        category=EventCategory.FRACTAL,
        title="Weekly clear",
        description="Bring food.",
        channel_id=channel_id,
        leader_discord_id=42,
        start_time=SERIES_ORIGIN,
        duration_minutes=90,
        repeat_frequency=RepeatFrequency.WEEKLY,
        repeat_days=(0,),
    )
    occurrence = store.create_occurrence(event.event_id, SERIES_WEEK4)
    if posted:
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
    return event, occurrence


def make_posted_recurring_event(store: EventStore) -> Any:
    """A recurring series, with the occurrence read back after it was posted.

    The helper above returns the row as it was created, before its message ids
    were stored. A command re-reads the occurrence before handing it to a view,
    so a view test has to start from the stored row to see the same post the
    commander is looking at.
    """
    event, occurrence = make_advanced_recurring_event(store)
    stored = store.get_occurrence(occurrence.occurrence_id)
    assert stored is not None
    return event, stored


class TestEditCommand:
    async def test_edit_rejects_users_without_the_create_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_posted_edit_event(store)
        interaction = make_interaction()

        await cast(Any, group.edit.callback)(group, interaction, event.event_id)

        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        kwargs = interaction.response.send_message.await_args.kwargs
        assert kwargs["ephemeral"] is True
        # An error, not a preview.
        assert "embeds" not in kwargs

    async def test_edit_rejects_unknown_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.edit.callback)(group, interaction, 999)

        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        assert (
            "does not exist or is over"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_edit_rejects_completed_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_posted_edit_event(store)
        store.set_occurrence_status(
            occurrence.occurrence_id,
            EventStatus.OVER,
        )
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.edit.callback)(group, interaction, event.event_id)

        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        assert (
            "does not exist or is over"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_edit_opens_preview_for_an_active_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_posted_edit_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.edit.callback)(group, interaction, event.event_id)

        interaction.response.send_message.assert_not_awaited()
        kwargs = preview_kwargs(interaction)
        assert len(kwargs["embeds"]) == 2
        assert isinstance(kwargs["view"], EventEditConfirmView)

    async def test_edit_preview_uses_the_live_occurrence_date(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_advanced_recurring_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.edit.callback)(group, interaction, event.event_id)

        # The preview must show the upcoming occurrence's date (week 4), not the
        # series origin (week 1) stored on the event.
        kwargs = preview_kwargs(interaction)
        preview = kwargs["embeds"][0]
        date_field = next(
            field for field in preview.fields if field.name == "📅 Date & Time"
        )
        assert date_field.value == f"<t:{int(SERIES_WEEK4.timestamp())}:f>"

    async def test_autocomplete_lists_only_active_events(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        active, _ = make_posted_edit_event(store)
        completed, completed_occurrence = make_posted_edit_event(store)
        store.set_occurrence_status(
            completed_occurrence.occurrence_id,
            EventStatus.OVER,
        )
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        choices = await group.active_event_id_autocomplete(interaction, "")

        values = [choice.value for choice in choices]
        assert active.event_id in values
        assert completed.event_id not in values

    async def test_autocomplete_filters_by_query(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        wing = store.create_event(
            category=EventCategory.RAID,
            title="Wing seven",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        store.create_occurrence(wing.event_id, FAR_FUTURE)
        dailies = store.create_event(
            category=EventCategory.FRACTAL,
            title="Daily fractals",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        store.create_occurrence(dailies.event_id, FAR_FUTURE)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        choices = await group.active_event_id_autocomplete(interaction, "wing")

        assert [choice.value for choice in choices] == [wing.event_id]

    async def test_autocomplete_returns_nothing_for_unauthorized_users(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        make_posted_edit_event(store)
        interaction = make_interaction()

        choices = await group.active_event_id_autocomplete(interaction, "")

        assert choices == []


class TestEditCommandOngoing:
    async def test_edit_opens_the_roster_only_editor(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_ongoing_edit_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.edit.callback)(
            group, interaction, event.event_id
        )

        # A running event's details are frozen, so the editor carries the
        # roster controls alone: no "Save changes" and no "Change something",
        # which are the paths into apply_event_edit.
        kwargs = preview_kwargs(interaction)
        view = kwargs["view"]
        assert isinstance(view, EventRosterEditView)
        labels = [
            item.label
            for item in view.children
            if isinstance(item, discord.ui.Button)
        ]
        assert labels == ["Add sign-ups", "Remove sign-ups"]
        assert view._draft.roster_only

    async def test_roster_only_preview_shows_the_live_status(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_ongoing_edit_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.edit.callback)(
            group, interaction, event.event_id
        )

        # The preview mirrors a message that is live right now, so it must not
        # render the event as OPEN the way a pending-changes preview does.
        preview, notice = preview_kwargs(interaction)["embeds"]
        assert preview.color is not None
        assert preview.color.value == STATUS_COLORS[EventStatus.ONGOING]
        assert "only its roster" in notice.description

    async def test_edit_rejects_an_occurrence_past_its_end(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Past its end but still ONGOING in the database, because the scheduler
        # has not run since. Its roster is history, so nothing is editable.
        group = EventCommands(fake_bot)
        event, occurrence = make_ongoing_edit_event(store)
        store.set_occurrence_start_time(
            occurrence.occurrence_id,
            datetime.now(UTC) - timedelta(minutes=event.duration_minutes + 1),
        )
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.edit.callback)(
            group, interaction, event.event_id
        )

        interaction.response.defer.assert_not_awaited()
        assert (
            "does not exist or is over"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_edit_drops_roster_members_who_left_the_server(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_ongoing_edit_event(store)
        for user_id, role, waitlisted in (
            (7, EventRole.QUICKNESS_HEAL, False),
            (8, EventRole.DPS, False),
        ):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=role,
                assigned_role=None if waitlisted else role,
                flex_roles=(),
                waitlisted=waitlisted,
            )
        # User 8 has left the server; user 7 is still here.
        guild = FakeGuild({7: "Still Here"})
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            guild=guild,
        )

        await cast(Any, group.edit.callback)(
            group, interaction, event.event_id
        )

        seated = [
            signup.discord_user_id
            for signup in store.get_signups(occurrence.occurrence_id)
        ]
        assert seated == [7]
        kwargs = preview_kwargs(interaction)
        assert "left the server" in kwargs["content"]
        # The preview that follows shows the roster as it stands after the
        # prune, not the one the departure was still on.
        rendered = "".join(
            f"{field.name}{field.value}"
            for field in kwargs["embeds"][0].fields
        )
        assert "<@7>" in rendered
        assert "<@8>" not in rendered

    async def test_edit_stops_when_the_check_retires_the_run(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_ongoing_edit_event(store)
        for user_id in (7, 8):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        # 8 has left, and the post their removal refreshes was deleted by
        # hand: the NotFound behind that retires this run and seeds the
        # series' next one, mid-check.
        guild = FakeGuild({7: "Still Here"})
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            guild=guild,
        )

        await cast(Any, group.edit.callback)(
            group, interaction, event.event_id
        )

        retired = store.get_occurrence(occurrence.occurrence_id)
        assert retired is not None
        assert retired.status is EventStatus.OVER
        # A preview here would offer save controls for a roster that is
        # history, against a draft holding the retired run's start time.
        assert interaction.followup.send.await_args is not None
        answer = interaction.followup.send.await_args
        assert "can no longer be edited" in answer.args[0]
        assert "view" not in answer.kwargs

    async def test_edit_answers_a_refused_reread_instead_of_hanging(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_ongoing_edit_event(store)
        for user_id in (7, 8):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        # 8 has left, and the store starts refusing reads once their removal
        # is committed - which is exactly where the preview reads the event
        # back.
        guild = FakeGuild({7: "Still Here"})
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
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            guild=guild,
        )

        await cast(Any, group.edit.callback)(
            group, interaction, event.event_id
        )

        # The interaction is deferred by then, so an escaping error would
        # leave the commander waiting on a follow-up that never comes.
        assert interaction.followup.send.await_args is not None
        answer = interaction.followup.send.await_args
        assert "could not be opened" in answer.args[0]

    async def test_edit_judges_the_run_by_the_clock_after_the_lookups(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_ongoing_edit_event(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        guild = FakeGuild({7: "Still Here"})
        real_fetch = guild.fetch_member

        async def end_the_run(user_id: int) -> Any:
            # The run reaches its end while the lookups are in flight: its end
            # lands after the moment the command was typed and before the
            # answer comes back.
            store.set_occurrence_start_time(
                occurrence.occurrence_id,
                datetime.now(UTC)
                - timedelta(minutes=event.duration_minutes),
            )
            return await real_fetch(user_id)

        guild.fetch_member = end_the_run  # type: ignore[method-assign]
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            guild=guild,
        )

        await cast(Any, group.edit.callback)(
            group, interaction, event.event_id
        )

        # Judged by the clock as it was when the command was typed, the run
        # still looks live, and the commander gets save controls for an event
        # that is over.
        assert interaction.followup.send.await_args is not None
        answer = interaction.followup.send.await_args
        assert "can no longer be edited" in answer.args[0]

    async def test_edit_keeps_the_roster_when_lookups_fail(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Discord being unreachable proves nothing about membership, so an
        # outage must never quietly empty a roster.
        group = EventCommands(fake_bot)
        event, occurrence = make_ongoing_edit_event(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        guild = MagicMock()
        guild.get_member = MagicMock(return_value=None)
        guild.fetch_member = AsyncMock(side_effect=forbidden_error(50001))
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            guild=guild,
        )

        await cast(Any, group.edit.callback)(
            group, interaction, event.event_id
        )

        assert len(store.get_signups(occurrence.occurrence_id)) == 1
        # Nobody was reported as removed, so the preview carries no note.
        assert preview_kwargs(interaction)["content"] is MISSING

    async def test_roster_session_stays_on_the_occurrence_it_opened(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A running event is minutes from ending, and the scheduler seeds the
        # series' next occurrence the moment it does. Re-resolving "the soonest
        # live occurrence" on each click would hand the picker next week's
        # roster, so a leader tidying up tonight's run would silently be
        # removing people from the one after it.
        group = EventCommands(fake_bot)
        event, occurrence = make_ongoing_edit_event(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            guild=FakeGuild({7: "Still Here"}),
        )
        await cast(Any, group.edit.callback)(
            group, interaction, event.event_id
        )
        view = preview_kwargs(interaction)["view"]
        assert isinstance(view, EventRosterEditView)

        # The run ends and the scheduler retires it, seeding tomorrow's.
        store.set_occurrence_start_time(
            occurrence.occurrence_id,
            datetime.now(UTC) - timedelta(minutes=event.duration_minutes + 1),
        )
        store.set_occurrence_status(
            occurrence.occurrence_id,
            EventStatus.OVER,
        )
        successor = store.create_occurrence(
            event.event_id,
            datetime.now(UTC) + timedelta(days=1),
        )
        store.add_signup(
            occurrence_id=successor.occurrence_id,
            discord_user_id=8,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        click = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
            guild=FakeGuild({}),
        )
        click.edit_original_response = AsyncMock()

        await view.remove_signups.callback(click)

        # The pinned run is over, so the session refuses rather than opening a
        # picker over the successor's roster - which must be untouched.
        kwargs = click.response.edit_message.await_args.kwargs
        assert "already ended" in kwargs["content"]
        assert kwargs["view"] is None
        assert [
            signup.discord_user_id
            for signup in store.get_signups(successor.occurrence_id)
        ] == [8]

    async def test_roster_removal_reads_the_event_back_after_checking(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_ongoing_edit_event(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        guild = FakeGuild({7: "User 7"})
        real_fetch = guild.fetch_member

        async def shorten_the_event(user_id: int) -> Any:
            # Another leader ends the run early while the picker's member
            # lookups are in flight.
            store.update_event(
                event_id=event.event_id,
                category=event.category,
                title=event.title,
                description=event.description,
                channel_id=event.channel_id,
                leader_discord_id=event.leader_discord_id,
                start_time=event.start_time,
                duration_minutes=5,
                repeat_frequency=event.repeat_frequency,
                repeat_days=event.repeat_days,
            )
            return await real_fetch(user_id)

        guild.fetch_member = shorten_the_event  # type: ignore[method-assign]
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
            roster_only=True,
        )
        view = EventRosterEditView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
            guild=guild,
        )
        interaction.edit_original_response = AsyncMock()

        await view.remove_signups.callback(interaction)

        # The run's end is read off the event, so judging it by the one this
        # picker opened with would draw removal controls over a roster that
        # has already ended and refuse the next click.
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert "already ended" in kwargs["content"]

    async def test_roster_removal_stays_available_while_running(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_ongoing_edit_event(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
            roster_only=True,
        )
        view = EventRosterEditView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.remove_signups.callback(interaction)

        assert interaction.edit_original_response.await_args is not None
        picker = interaction.edit_original_response.await_args.kwargs["view"]
        assert isinstance(picker, RemoveSignupsView)


class TestDepartedSummary:
    def test_names_a_single_departure(self) -> None:
        summary = _departed_summary([7], {7: "Wanderer"})

        assert summary == (
            "Removed Wanderer from the roster: they have left the server."
        )

    def test_names_several_departures(self) -> None:
        summary = _departed_summary([7, 8], {7: "Wanderer", 8: "Drifter"})

        assert summary == (
            "Removed Wanderer, Drifter from the roster: they have left the "
            "server."
        )

    def test_falls_back_to_the_id_when_the_name_is_unknown(self) -> None:
        # Discord could not be reached for them, but they still left.
        summary = _departed_summary([7], {})

        assert summary is not None
        assert "Member 7" in summary

    def test_reports_nothing_when_nobody_left(self) -> None:
        assert _departed_summary([], {}) is None

    def test_caps_a_mass_departure_at_the_content_budget(self) -> None:
        # A whole WvW roster leaving would otherwise build a message Discord
        # refuses - after the removals are already committed, so the commander
        # would be left with no answer at all.
        departed = list(range(1, 61))
        names = {user_id: "N" * 100 for user_id in departed}

        summary = _departed_summary(departed, names)

        assert summary is not None
        assert len(summary) < 2000
        # Whoever did not fit is still accounted for.
        assert "others" in summary
        named = summary.count("N" * 100)
        assert named < len(departed)
        assert f"and {len(departed) - named} others" in summary

    def test_a_single_overlong_name_is_still_reported(self) -> None:
        # The budget never drops the only entry it has, so the message stays
        # meaningful rather than reading as "and 1 other".
        summary = _departed_summary([7], {7: "N" * 100})

        assert summary is not None
        assert "N" * 100 in summary
        assert "other" not in summary


class TestPingRolesEndToEnd:
    async def test_posting_stores_the_roles_and_pings_them(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        fake_bot._config = default_config(event_ping_role_ids=(10, 20))
        draft = replace(make_complete_draft(), ping_role_ids=(10, 20))
        view = EventConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()

        await press_post(view, interaction)

        stored = store.get_event(1)
        assert stored is not None
        assert stored.ping_role_ids == (10, 20)
        # The mentions are the message content, so they land above the embed.
        assert channel.sent[0]["content"] == "<@&10> <@&20>"

    async def test_editing_replaces_the_roles_without_re_pinging(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, _ = make_posted_edit_event(store, ping_role_ids=(10,))
        draft = draft_from_event(event, ZoneInfo("UTC"))
        # The edit session starts from what the event already pings.
        assert draft.ping_role_ids == (10,)
        draft.ping_role_ids = (20, 30)
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        updated = store.get_event(event.event_id)
        assert updated is not None
        assert updated.ping_role_ids == (20, 30)
        # An edit refreshes the existing message rather than posting a new one,
        # so nobody is pinged a second time.
        assert channel.sent == []
        edit = channel.partial_message.edit.await_args
        assert edit is not None
        assert "content" not in edit.kwargs


class TestRequirementsEndToEnd:
    async def test_posting_stores_the_requirements_and_shows_them(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = replace(make_complete_draft(), requirements="Level 80")
        view = EventConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()

        await press_post(view, interaction)

        stored = store.get_event(1)
        assert stored is not None
        assert stored.requirements == "Level 80"
        embed = channel.sent[0]["embed"]
        assert any(
            field.name == "📌 Requirements" and field.value == "Level 80"
            for field in embed.fields
        )

    async def test_a_forum_post_event_announces_what_the_schedule_step_took(
        self,
        store: EventStore,
    ) -> None:
        # The whole path a commander takes: the requirements typed in the
        # schedule step, the event posted into a forum post, and the separate
        # announcement sent to the ping channel.
        post = FakeForumPost()
        ping_channel = FakeChannel(channel_id=4321)
        bot = forum_post_bot(store, post, ping_channel=ping_channel)
        bot._config = replace(
            bot._config,
            event_create_role_id=EVENT_CREATE_ROLE_ID,
            event_ping_role_ids=(11,),
        )
        draft = EventDraft(
            leader_discord_id=42,
            category=EventCategory.STORY,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=post.id,
            ping_role_ids=(11,),
        )
        schedule = EventScheduleModal(bot, draft)
        schedule.start_input._value = FUTURE_START_TEXT
        schedule.duration_input._value = "01:30"
        schedule.repeat._values = ["no"]
        schedule.mentee._values = ["no"]
        schedule.requirements_input._value = "Level 80, exotic gear"
        await schedule.on_submit(make_interaction())
        view = EventConfirmView(bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()

        await press_post(view, interaction)

        # The post carries the section, and no mentions of its own.
        assert post.sent[0]["content"] is None
        assert any(
            field.name == "📌 Requirements"
            and field.value == "Level 80, exotic gear"
            for field in post.sent[0]["embed"].fields
        )
        announcement = ping_channel.sent[0]["content"]
        assert announcement.startswith("<@&11>")
        assert "📌 **Requirements:** Level 80, exotic gear" in announcement

    async def test_a_channel_post_carries_the_requirements_only_once(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # In a channel the mentions ride above the embed, which already shows
        # the section, so the ping line itself stays just the mentions.
        fake_bot._config = default_config(event_ping_role_ids=(10,))
        draft = replace(
            make_complete_draft(),
            ping_role_ids=(10,),
            requirements="Level 80",
        )
        view = EventConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()

        await press_post(view, interaction)

        assert channel.sent[0]["content"] == "<@&10>"

    async def test_editing_can_clear_the_requirements(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, _ = make_posted_edit_event(store, requirements="Level 80")
        draft = draft_from_event(event, ZoneInfo("UTC"))
        # The edit session starts from the event's current requirements.
        assert draft.requirements == "Level 80"
        modal = EventFieldEditModal(fake_bot, draft, "requirements")
        assert modal.field_input.default == "Level 80"
        assert modal.field_input.required is False
        modal.field_input._value = ""
        await modal.on_submit(make_interaction(message=ephemeral_message()))
        assert draft.requirements == ""
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        updated = store.get_event(event.event_id)
        assert updated is not None
        assert updated.requirements == ""

    def test_the_full_change_list_offers_the_requirements(self) -> None:
        assert "requirements" in [
            option.value for option in ChangeFieldSelect().options
        ]

    async def test_choosing_it_opens_the_requirements_modal(self) -> None:
        draft = replace(make_complete_draft(), requirements="Level 80")
        view = ChangeFieldView(make_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await view.handle_choice(interaction, "requirements")

        modal = interaction.response.send_modal.await_args.args[0]
        assert isinstance(modal, EventFieldEditModal)
        label = next(
            item
            for item in modal.children
            if isinstance(item, discord.ui.Label)
        )
        assert label.text == "Requirements"
        assert label.description == "Event Requirements (Leave blank for none)"


class TestMaxParticipantsOption:
    def headcount_draft(self) -> EventDraft:
        return replace(
            make_complete_draft(),
            category=EventCategory.OPEN_WORLD,
        )

    async def offered_fields(self, draft: EventDraft) -> list[str]:
        view = EventConfirmView(make_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await cast(Any, view.change_something.callback)(interaction)

        change_view = awaited_kwargs(interaction.response.send_message)[
            "view"
        ]
        select = next(
            item
            for item in change_view.children
            if isinstance(item, ChangeFieldSelect)
        )
        return [option.value for option in select.options]

    async def test_only_a_headcount_event_offers_it(self) -> None:
        assert "max_participants" in await self.offered_fields(
            self.headcount_draft()
        )
        # A role-based squad is sized by its composition, so it has no cap
        # of its own to change.
        assert "max_participants" not in await self.offered_fields(
            make_complete_draft()
        )

    async def submit(self, draft: EventDraft, text: str) -> Any:
        modal = EventFieldEditModal(make_bot(), draft, "max_participants")
        modal.field_input._value = text
        interaction = make_interaction(message=ephemeral_message())
        await modal.on_submit(interaction)
        return interaction

    async def test_choosing_it_opens_the_modal_on_the_current_size(
        self,
    ) -> None:
        draft = self.headcount_draft()
        view = ChangeFieldView(make_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await view.handle_choice(interaction, "max_participants")

        modal = interaction.response.send_modal.await_args.args[0]
        assert isinstance(modal, EventFieldEditModal)
        label = next(
            item
            for item in modal.children
            if isinstance(item, discord.ui.Label)
        )
        assert label.text == "Max participants"
        assert label.description == (
            "0 for no limit, up to 500. -1 resets to the category's default."
        )
        # The category's own squad size until the commander sets one.
        assert modal.field_input.default == "50"
        draft.max_participants = 0
        reopened = EventFieldEditModal(make_bot(), draft, "max_participants")
        assert reopened.field_input.default == "0"

    async def test_a_cap_returns_to_the_preview_showing_it(self) -> None:
        draft = self.headcount_draft()

        interaction = await self.submit(draft, "120")

        assert draft.max_participants == 120
        previewed = awaited_kwargs(interaction.response.edit_message)
        assert isinstance(previewed["view"], EventConfirmView)
        names = [field.name for field in previewed["embeds"][0].fields]
        assert "👥 Participants (0/120)" in names

    async def test_zero_lifts_the_cap(self) -> None:
        draft = self.headcount_draft()

        await self.submit(draft, "0")

        assert draft.max_participants == 0
        assert draft.to_event().capacity.total is None

    async def test_the_category_size_is_not_stored_as_a_cap(self) -> None:
        draft = replace(self.headcount_draft(), max_participants=120)

        await self.submit(draft, "50")

        # Back to following the category, so a later change of category
        # brings that category's own size with it.
        assert draft.max_participants is None
        draft.category = EventCategory.STORY
        assert draft.to_event().capacity.total == 5

    async def test_minus_one_resets_to_the_category_default(self) -> None:
        draft = replace(self.headcount_draft(), max_participants=120)

        interaction = await self.submit(draft, "-1")

        assert draft.max_participants is None
        names = [
            field.name
            for field in awaited_kwargs(interaction.response.edit_message)[
                "embeds"
            ][0].fields
        ]
        assert "👥 Participants (0/50)" in names
        # A reset follows the category, as a cap never set does.
        draft.category = EventCategory.STORY
        assert draft.to_event().capacity.total == 5

    async def test_an_out_of_range_cap_offers_a_retry(self) -> None:
        draft = replace(self.headcount_draft(), max_participants=120)

        interaction = await self.submit(draft, "501")

        assert draft.max_participants == 120
        retry = awaited_kwargs(interaction.response.edit_message)
        assert "0 (no limit) to 500" in retry["content"]
        assert isinstance(retry["view"], RetryFieldEditView)

    def test_a_role_based_category_drops_the_cap(self) -> None:
        draft = replace(self.headcount_draft(), max_participants=30)
        draft.category = EventCategory.RAID

        assert draft.to_event().max_participants is None

    async def test_posting_stores_the_cap(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = replace(self.headcount_draft(), max_participants=120)
        view = EventConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()

        await press_post(view, interaction)

        stored = store.get_event(1)
        assert stored is not None
        assert stored.max_participants == 120
        # The leader is signed up for their own event, so the first post
        # already counts them.
        assert any(
            field.name == "👥 Participants (1/120)"
            for field in channel.sent[0]["embed"].fields
        )

    async def test_saving_a_lower_cap_waitlists_the_latest_signups(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event = store.create_event(
            category=EventCategory.OPEN_WORLD,
            title="Meta Train",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, FAR_FUTURE)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        joined = FAR_FUTURE - timedelta(days=2)
        for user_id in range(1, 6):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=False,
                now=joined + timedelta(minutes=user_id),
            )
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        modal = EventFieldEditModal(fake_bot, draft, "max_participants")
        modal.field_input._value = "3"
        preview = make_interaction(message=ephemeral_message())

        await modal.on_submit(preview)

        # The preview shows the seats the save will leave, not the roster as
        # it stands under the old size.
        names = [
            field.name
            for field in awaited_kwargs(preview.response.edit_message)[
                "embeds"
            ][0].fields
        ]
        assert "👥 Participants (3/3)" in names
        assert "⌛️ Waitlist" in names
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await EventEditConfirmView(fake_bot, draft).save_changes.callback(
            interaction
        )

        updated = store.get_event(event.event_id)
        assert updated is not None
        assert updated.max_participants == 3
        signups = store.get_signups(occurrence.occurrence_id)
        assert [
            signup.discord_user_id
            for signup in signups
            if signup.waitlisted
        ] == [4, 5]


class TestMenteeSlotOption:
    def test_the_schedule_step_asks_for_it(self) -> None:
        modal = EventScheduleModal(make_bot(), make_complete_draft())
        labels = [
            item
            for item in modal.children
            if isinstance(item, discord.ui.Label)
        ]

        # The fifth and last component Discord allows a modal.
        assert len(labels) == 5
        (mentee,) = (
            label for label in labels if label.component is modal.mentee
        )
        assert mentee.text == "Offer a mentee slot for Commander training?"
        # Pre-selected, so a commander who wants none can pass it by.
        assert [
            option.value for option in modal.mentee.options if option.default
        ] == ["no"]

    async def test_the_schedule_step_stores_the_answer(self) -> None:
        draft = make_complete_draft()
        modal = EventScheduleModal(make_bot(), draft)
        modal.start_input._value = FUTURE_START_TEXT
        modal.duration_input._value = "01:30"
        modal.repeat._values = ["no"]
        modal.mentee._values = ["yes"]

        await modal.on_submit(make_interaction())

        assert draft.mentee_enabled is True
        assert draft.to_event().mentee_enabled is True
        # Reopened, the modal shows what was answered.
        reopened = EventScheduleModal(make_bot(), draft)
        assert [
            option.value
            for option in reopened.mentee.options
            if option.default
        ] == ["yes"]

    async def test_change_something_turns_it_on_and_off(self) -> None:
        assert "mentee" in [
            option.value for option in ChangeFieldSelect().options
        ]
        draft = make_complete_draft()
        view = ChangeFieldView(make_bot(), draft)
        interaction = make_interaction(message=ephemeral_message())

        await view.handle_choice(interaction, "mentee")

        kwargs = interaction.response.edit_message.await_args.kwargs
        picker = kwargs["view"]
        assert isinstance(picker, MenteeSlotPickView)
        assert "mentee" in kwargs["content"]

        await picker.mentee_yes.callback(
            make_interaction(message=ephemeral_message())
        )
        assert draft.mentee_enabled is True
        preview = make_interaction(message=ephemeral_message())
        await picker.mentee_no.callback(preview)
        assert draft.mentee_enabled is False
        # Back to the preview either way.
        previewed = awaited_kwargs(preview.response.edit_message)
        assert len(previewed["embeds"]) == 2

    async def test_posting_stores_it_and_advertises_the_open_slot(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        draft = replace(make_complete_draft(), mentee_enabled=True)
        view = EventConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()

        await press_post(view, interaction)

        stored = store.get_event(1)
        assert stored is not None
        assert stored.mentee_enabled is True
        assert any(
            field.name == "🎓 Mentee" and field.value == "Open"
            for field in channel.sent[0]["embed"].fields
        )

    async def test_editing_can_turn_it_off(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store, mentee_enabled=True)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        assert draft.mentee_enabled is True
        await MenteeSlotPickView(fake_bot, draft).mentee_no.callback(
            make_interaction(message=ephemeral_message())
        )
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        updated = store.get_event(event.event_id)
        assert updated is not None
        assert updated.mentee_enabled is False


def awaited_kwargs(mock: Any) -> dict[str, Any]:
    """The keyword arguments a mock was last awaited with."""
    await_args = mock.await_args
    assert await_args is not None
    return await_args.kwargs


MENTEE_QUESTION = (
    "<@7> is looking for a mentee for this event for Commander training. "
    "Would you like to sign up?"
)


class TestMenteeSignup:
    def make_event(
        self,
        store: EventStore,
        *,
        repeat_frequency: RepeatFrequency = RepeatFrequency.NONE,
        leader_discord_id: int = 7,
        mentee_enabled: bool = True,
    ) -> Any:
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border skirmish",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=leader_discord_id,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=repeat_frequency,
            repeat_days=(),
            mentee_enabled=mentee_enabled,
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        stored = store.get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        return event, stored

    def seat(
        self,
        store: EventStore,
        occurrence: Any,
        user_id: int,
        *,
        mentee: bool = False,
    ) -> None:
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=user_id,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        if mentee:
            store.set_signup_mentee(occurrence.occurrence_id, user_id, True)

    def mentee_of(self, store: EventStore, occurrence: Any, user_id: int):
        signup = store.get_signup(occurrence.occurrence_id, user_id)
        assert signup is not None
        return signup.mentee

    def flow_interaction(self) -> Any:
        interaction = make_interaction(message=ephemeral_message())
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def finalize(self, fake_bot: Any, event: Any, occurrence: Any):
        interaction = self.flow_interaction()
        await SignupFlow(fake_bot, event, occurrence, 42).finalize(
            interaction
        )
        return awaited_kwargs(interaction.edit_original_response)

    async def test_a_sign_up_ends_with_the_mentee_question(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)

        kwargs = await self.finalize(fake_bot, event, occurrence)

        assert kwargs["content"] == (
            f"You signed up for the event.\n\n{MENTEE_QUESTION}"
        )
        view = kwargs["view"]
        assert isinstance(view, MenteeChoiceView)
        assert [
            item.label
            for item in view.children
            if isinstance(item, discord.ui.Button)
        ] == ["Yes", "No", "No, never ask again for this event"]
        # Signing up is not asking: the member has no claim until they answer.
        assert self.mentee_of(store, occurrence, 42) is MenteeStatus.NONE

    @pytest.mark.parametrize(
        ("leader", "mentee_enabled", "declined"),
        [
            # The leader cannot be their own mentee.
            (42, True, False),
            # Nothing to ask about on an event that offers no slot.
            (7, False, False),
            # "Never ask again" holds for this event.
            (7, True, True),
        ],
    )
    async def test_the_question_is_not_asked_when_it_does_not_apply(
        self,
        fake_bot: Any,
        store: EventStore,
        leader: int,
        mentee_enabled: bool,
        declined: bool,
    ) -> None:
        event, occurrence = self.make_event(
            store,
            leader_discord_id=leader,
            mentee_enabled=mentee_enabled,
        )
        if declined:
            store.set_mentee_question_declined(event.event_id, 42, True)

        kwargs = await self.finalize(fake_bot, event, occurrence)

        assert kwargs["content"] == "You signed up for the event."
        assert kwargs["view"] is None

    async def test_never_asking_on_one_event_still_asks_on_another(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        declined_event, _ = self.make_event(store)
        store.set_mentee_question_declined(declined_event.event_id, 42, True)
        event, occurrence = self.make_event(store)

        kwargs = await self.finalize(fake_bot, event, occurrence)

        assert isinstance(kwargs["view"], MenteeChoiceView)

    async def test_a_repeating_event_asks_it_after_automatic_sign_up(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )

        kwargs = await self.finalize(fake_bot, event, occurrence)
        auto = kwargs["view"]
        assert isinstance(auto, AutoSignupChoiceView)
        assert MENTEE_QUESTION not in kwargs["content"]
        answer = make_interaction(message=ephemeral_message())
        await auto.auto_yes.callback(answer)

        answered = answer.response.edit_message.await_args.kwargs
        assert answered["content"] == (
            "You will be signed up automatically for future occurrences of "
            f"this event.\n\n{MENTEE_QUESTION}"
        )
        assert isinstance(answered["view"], MenteeChoiceView)

    async def test_no_mentee_question_after_signing_out_meanwhile(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(
            store,
            repeat_frequency=RepeatFrequency.DAILY,
        )
        kwargs = await self.finalize(fake_bot, event, occurrence)
        store.remove_signup(occurrence.occurrence_id, 42)
        answer = make_interaction(message=ephemeral_message())

        await kwargs["view"].auto_no.callback(answer)

        answered = answer.response.edit_message.await_args.kwargs
        assert MENTEE_QUESTION not in answered["content"]
        assert answered["view"] is None

    async def answer_yes(self, fake_bot: Any, event: Any, occurrence: Any):
        interaction = make_interaction(message=ephemeral_message())
        interaction.edit_original_response = AsyncMock()
        view = MenteeChoiceView(fake_bot, event, occurrence, 42)
        await view.mentee_yes.callback(interaction)
        return awaited_kwargs(interaction.edit_original_response)["content"]

    async def test_yes_takes_the_open_slot(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 42)

        content = await self.answer_yes(fake_bot, event, occurrence)

        assert content == "You signed up as the **mentee** for this event."
        assert self.mentee_of(store, occurrence, 42) is MenteeStatus.MENTEE

    async def test_yes_joins_the_mentee_waitlist_when_it_is_taken(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 11, mentee=True)
        self.seat(store, occurrence, 42)

        content = await self.answer_yes(fake_bot, event, occurrence)

        assert "already taken" in content
        assert "mentee **waitlist**" in content
        assert (
            self.mentee_of(store, occurrence, 42) is MenteeStatus.WAITLISTED
        )

    async def test_yes_from_the_event_waitlist_waits_for_a_seat(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=42,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )

        content = await self.answer_yes(fake_bot, event, occurrence)

        assert "once you have a seat" in content
        assert (
            self.mentee_of(store, occurrence, 42) is MenteeStatus.WAITLISTED
        )

    async def test_yes_after_the_slot_was_turned_off_changes_nothing(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 42)
        stale = event
        event = replace(event, mentee_enabled=False)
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

        content = await self.answer_yes(fake_bot, stale, occurrence)

        assert "no longer looking for a mentee" in content
        assert self.mentee_of(store, occurrence, 42) is MenteeStatus.NONE

    async def test_no_stores_nothing_and_never_is_remembered(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 42)
        view = MenteeChoiceView(fake_bot, event, occurrence, 42)
        declined = make_interaction(message=ephemeral_message())

        await view.mentee_no.callback(declined)

        assert (
            declined.response.edit_message.await_args.kwargs["content"]
            == "You were not signed up as the mentee."
        )
        assert self.mentee_of(store, occurrence, 42) is MenteeStatus.NONE
        assert not store.mentee_question_declined(event.event_id, 42)

        never = make_interaction(message=ephemeral_message())
        await view.mentee_never.callback(never)

        assert store.mentee_question_declined(event.event_id, 42)
        assert "will not be asked" in (
            never.response.edit_message.await_args.kwargs["content"]
        )

    async def test_never_is_not_stored_for_an_event_with_no_runs_left(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        store.retire_event(event.event_id, [])
        interaction = make_interaction(message=ephemeral_message())

        await MenteeChoiceView(
            fake_bot, event, occurrence, 42
        ).mentee_never.callback(interaction)

        assert not store.mentee_question_declined(event.event_id, 42)
        assert "no runs left" in (
            interaction.response.edit_message.await_args.kwargs["content"]
        )

    async def test_pressing_sign_up_again_asks_a_member_on_the_roster(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # An automatic sign-up never asks, so this is how a member it seated
        # gets to volunteer.
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 42)
        interaction = make_interaction()

        await start_signup_flow(
            fake_bot,
            interaction,
            occurrence.occurrence_id,
        )

        kwargs = interaction.response.send_message.await_args
        assert kwargs.args[0] == (
            "You are already signed up for this event.\n\n"
            f"{MENTEE_QUESTION}"
        )
        assert isinstance(kwargs.kwargs["view"], MenteeChoiceView)

    async def test_pressing_sign_up_again_says_where_the_claim_stands(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 11, mentee=True)
        self.seat(store, occurrence, 42, mentee=True)
        interaction = make_interaction()

        await start_signup_flow(
            fake_bot,
            interaction,
            occurrence.occurrence_id,
        )

        kwargs = interaction.response.send_message.await_args
        assert kwargs.args[0] == (
            "You are already signed up for this event. You are also on the "
            "mentee **waitlist**."
        )
        assert "view" not in kwargs.kwargs

    async def press_sign_out(self, fake_bot: Any, occurrence: Any) -> Any:
        interaction = make_interaction()
        interaction.client = fake_bot
        button = EventSignOutButton(occurrence.occurrence_id)
        await button.callback(interaction)
        return interaction.response.send_message.await_args

    async def test_sign_out_asks_whether_it_is_the_event_or_the_slot(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 42, mentee=True)

        sent = await self.press_sign_out(fake_bot, occurrence)

        assert "sign out of the event, or sign out of being the mentee" in (
            sent.args[0]
        )
        view = sent.kwargs["view"]
        assert isinstance(view, SignOutChoiceView)
        assert [
            item.label
            for item in view.children
            if isinstance(item, discord.ui.Button)
        ] == ["Event", "Mentee"]

    async def test_sign_out_from_the_mentee_waitlist_names_it(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 11, mentee=True)
        self.seat(store, occurrence, 42, mentee=True)

        sent = await self.press_sign_out(fake_bot, occurrence)

        assert "leave the mentee waitlist" in sent.args[0]
        assert isinstance(sent.kwargs["view"], SignOutChoiceView)

    async def test_a_claim_hidden_by_a_switched_off_slot_can_still_go(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, mentee_enabled=False)
        self.seat(store, occurrence, 42, mentee=True)

        sent = await self.press_sign_out(fake_bot, occurrence)

        assert "not looking for a mentee right now" in sent.args[0]
        view = sent.kwargs["view"]
        assert isinstance(view, SignOutChoiceView)
        interaction = make_interaction(message=ephemeral_message())
        interaction.edit_original_response = AsyncMock()

        await view.sign_out_mentee.callback(interaction)

        # Only the claim went, so turning the slot back on will not restore it.
        assert self.mentee_of(store, occurrence, 42) is MenteeStatus.NONE

    async def test_sign_out_without_a_claim_confirms_as_before(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 42)

        sent = await self.press_sign_out(fake_bot, occurrence)

        assert sent.args[0] == "Would you like to be removed from this event?"
        assert isinstance(sent.kwargs["view"], SignOutConfirmView)

    async def test_mentee_gives_up_the_slot_and_keeps_the_seat(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 42, mentee=True)
        self.seat(store, occurrence, 11, mentee=True)
        interaction = make_interaction(message=ephemeral_message())
        interaction.edit_original_response = AsyncMock()

        await SignOutChoiceView(
            fake_bot, event, occurrence
        ).sign_out_mentee.callback(interaction)

        assert awaited_kwargs(interaction.edit_original_response)[
            "content"
        ] == (
            "You are no longer signed up as the mentee. You are still signed "
            "up for the event."
        )
        assert self.mentee_of(store, occurrence, 42) is MenteeStatus.NONE
        assert self.mentee_of(store, occurrence, 11) is MenteeStatus.MENTEE
        # The next in line is told in the thread.
        announcement = channel.thread.send.await_args
        assert announcement is not None
        assert announcement.args[0] == (
            "🔀 **Roster update**\n└ <@11> moved up from the mentee waitlist "
            "and is now the 🎓 mentee"
        )
        # The post shows who holds the slot now.
        embed = channel.partial_message.edit.await_args.kwargs["embed"]
        assert any(
            field.name == "🎓 Mentee" and field.value == "<@11>"
            for field in embed.fields
        )

    async def test_event_signs_out_and_hands_the_slot_on(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 42, mentee=True)
        self.seat(store, occurrence, 11, mentee=True)
        interaction = make_interaction(message=ephemeral_message())
        interaction.edit_original_response = AsyncMock()

        await SignOutChoiceView(
            fake_bot, event, occurrence
        ).sign_out_event.callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 42) is None
        assert self.mentee_of(store, occurrence, 11) is MenteeStatus.MENTEE
        assert awaited_kwargs(interaction.edit_original_response)[
            "content"
        ] == "You were removed from the event."

    async def test_mentee_after_the_event_ended_changes_nothing(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 42, mentee=True)
        store.set_occurrence_status(occurrence.occurrence_id, EventStatus.OVER)
        interaction = make_interaction(message=ephemeral_message())
        interaction.edit_original_response = AsyncMock()

        await SignOutChoiceView(
            fake_bot, event, occurrence
        ).sign_out_mentee.callback(interaction)

        assert "already ended" in (
            awaited_kwargs(interaction.edit_original_response)["content"]
        )
        assert self.mentee_of(store, occurrence, 42) is MenteeStatus.MENTEE

    async def test_handing_the_lead_to_the_mentee_announces_the_next(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 11, mentee=True)
        self.seat(store, occurrence, 12, mentee=True)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.leader_discord_id = 11
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await EventEditConfirmView(fake_bot, draft).save_changes.callback(
            interaction
        )

        assert self.mentee_of(store, occurrence, 11) is MenteeStatus.NONE
        assert self.mentee_of(store, occurrence, 12) is MenteeStatus.MENTEE
        announcement = channel.thread.send.await_args
        assert announcement is not None
        assert announcement.args[0] == (
            "🔀 **Roster update**\n└ <@12> moved up from the mentee waitlist "
            "and is now the 🎓 mentee"
        )

    async def edit_lead_and_category(
        self,
        fake_bot: Any,
        store: EventStore,
        claims: tuple[int, ...],
    ) -> Any:
        """Hand the lead to member 11 and shrink the squad in one edit.

        Members 11, 13 and three others fill a Story squad's five seats in
        sign-up order, so member 12 - the last to sign up - loses their seat
        when the category changes. Claims are made in the order given.
        """
        event, occurrence = self.make_event(store)
        joined = FAR_FUTURE - timedelta(days=2)
        for minutes, user_id in enumerate((11, 13, 21, 22, 23, 12)):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=False,
                now=joined + timedelta(minutes=minutes),
            )
        for minutes, user_id in enumerate(claims):
            store.set_signup_mentee(
                occurrence.occurrence_id,
                user_id,
                True,
                joined + timedelta(hours=1, minutes=minutes),
            )
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.leader_discord_id = 11
        draft.category = EventCategory.STORY
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()
        await EventEditConfirmView(fake_bot, draft).save_changes.callback(
            interaction
        )
        return occurrence

    def mentee_announcements(self, channel: FakeChannel) -> list[str]:
        return [
            line
            for call in channel.thread.send.await_args_list
            for line in call.args[0].splitlines()
            if "mentee" in line
        ]

    async def test_an_edit_names_only_whoever_ends_up_with_the_slot(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The new lead hands the slot to member 12, who asked next; the
        # smaller squad then unseats 12, handing it on to member 13.
        occurrence = await self.edit_lead_and_category(
            fake_bot, store, (11, 12, 13)
        )

        assert self.mentee_of(store, occurrence, 13) is MenteeStatus.MENTEE
        assert self.mentee_announcements(channel) == [
            "└ <@13> moved up from the mentee waitlist and is now the 🎓 "
            "mentee"
        ]

    async def test_an_edit_that_hands_the_slot_on_and_back_names_nobody(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # Member 12 is handed the slot by the new lead and loses their seat
        # to the smaller squad in the same edit, with nobody seated waiting.
        occurrence = await self.edit_lead_and_category(
            fake_bot, store, (11, 12)
        )

        assert (
            self.mentee_of(store, occurrence, 12) is MenteeStatus.WAITLISTED
        )
        assert self.mentee_announcements(channel) == []

    def settings_labels(self, view: SignupSettingsView) -> list[str]:
        return [
            item.label or ""
            for item in view.children
            if isinstance(item, discord.ui.Button)
        ]

    async def test_settings_show_and_undo_never_ask_again(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        store.set_mentee_question_declined(event.event_id, 42, True)

        view = SignupSettingsView(fake_bot, event, occurrence, 42)

        assert "Ask me about the mentee slot again" in self.settings_labels(
            view
        )
        assert "Mentee question for this event: **never ask**" in (
            _describe_signup_settings(fake_bot, event, 42)
        )
        button = next(
            item
            for item in view.children
            if isinstance(item, discord.ui.Button)
            and item.label == "Ask me about the mentee slot again"
        )
        interaction = make_interaction(message=ephemeral_message())

        await button.callback(interaction)

        assert not store.mentee_question_declined(event.event_id, 42)
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "never ask" not in kwargs["content"]
        assert "Press **Sign up**" in kwargs["content"]
        assert "Ask me about the mentee slot again" not in (
            self.settings_labels(kwargs["view"])
        )

    def test_settings_say_nothing_about_a_slot_the_event_lacks(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, mentee_enabled=False)
        store.set_mentee_question_declined(event.event_id, 42, True)

        view = SignupSettingsView(fake_bot, event, occurrence, 42)

        assert "Ask me about the mentee slot again" not in (
            self.settings_labels(view)
        )
        assert "Mentee" not in _describe_signup_settings(fake_bot, event, 42)


class TestEventEditConfirmView:
    async def save_with_new_leader(
        self,
        fake_bot: Any,
        store: EventStore,
        repeat_frequency: RepeatFrequency = RepeatFrequency.DAILY,
    ) -> Any:
        """Hand the lead to member 11, who is signed up for the next run."""
        event, occurrence = make_posted_edit_event(
            store,
            repeat_frequency=repeat_frequency,
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=11,
            role=EventRole.ALACRITY_HEAL,
            assigned_role=EventRole.ALACRITY_HEAL,
            flex_roles=(EventRole.DPS,),
            waitlisted=False,
        )
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.leader_discord_id = 11
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()
        await EventEditConfirmView(fake_bot, draft).save_changes.callback(
            interaction
        )
        return event

    async def test_a_new_leader_is_signed_up_for_later_runs(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event = await self.save_with_new_leader(fake_bot, store)

        updated = store.get_event(event.event_id)
        assert updated is not None
        assert updated.leader_discord_id == 11
        auto = store.get_auto_signup(event.event_id, 11)
        assert auto is not None
        assert auto.choice is AutoSignupChoice.YES
        assert auto.role is EventRole.ALACRITY_HEAL
        assert auto.flex_roles == (EventRole.DPS,)

    async def test_a_new_leader_of_a_one_off_event_gets_nothing_stored(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event = await self.save_with_new_leader(
            fake_bot,
            store,
            RepeatFrequency.NONE,
        )

        assert store.get_auto_signup(event.event_id, 11) is None

    async def test_failed_refresh_keeps_the_edit_and_omits_exception_payload(
        self,
        fake_bot: Any,
        store: EventStore,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.title = "Edited Title"
        secret = "private-database-error-payload"
        monkeypatch.setattr(
            "gw2bot.events.posting.refresh_occurrence_message",
            AsyncMock(side_effect=SQLAlchemyError(secret)),
        )
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,), message=ephemeral_message()
        )
        interaction.edit_original_response = AsyncMock()
        caplog.set_level(logging.DEBUG)

        await EventEditConfirmView(fake_bot, draft).save_changes.callback(interaction)

        updated = store.get_event(event.event_id)
        current = store.get_occurrence(occurrence.occurrence_id)
        assert updated is not None and updated.title == "Edited Title"
        assert current is not None and current.needs_refresh
        reply = interaction.edit_original_response.await_args
        assert reply is not None
        assert "out of date" in reply.kwargs["content"]
        assert "Could not update posted occurrence after edit" in caplog.text
        assert secret not in caplog.text

    async def test_save_changes_updates_event_and_refreshes_message(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.title = "Edited Title"
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        updated = store.get_event(event.event_id)
        assert updated is not None
        assert updated.title == "Edited Title"
        channel.partial_message.edit.assert_awaited()
        interaction.edit_original_response.assert_awaited()
        assert interaction.edit_original_response.await_args is not None
        assert (
            "was updated"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_save_changes_reschedules_the_posted_occurrence(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        new_start = datetime(2107, 2, 5, 21, 0, tzinfo=UTC)
        draft.start_time = new_start
        draft.start_text = "02.05.2107 21:00"
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        rescheduled = store.get_occurrence(occurrence.occurrence_id)
        assert rescheduled is not None
        assert rescheduled.start_time == new_start
        # The reschedule forces the thread name to update.
        channel.thread.edit.assert_awaited()

    async def test_editing_recurring_event_does_not_reschedule_on_no_date_change(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # Drive the whole flow through the command so the draft is hydrated the
        # way production does; a regression in either the hydration source or
        # the reschedule guard drags the occurrence back to the series origin.
        group = EventCommands(fake_bot)
        event, occurrence = make_advanced_recurring_event(store)
        open_interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))
        await cast(Any, group.edit.callback)(
            group, open_interaction, event.event_id
        )
        view = preview_kwargs(open_interaction)["view"]
        assert isinstance(view, EventEditConfirmView)

        # Change only the title, then save through the real preview view.
        view._draft.title = "Renamed clear"
        save_interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        save_interaction.edit_original_response = AsyncMock()
        await view.save_changes.callback(save_interaction)

        # The upcoming occurrence must NOT be dragged back to the series origin.
        reloaded = store.get_occurrence(occurrence.occurrence_id)
        assert reloaded is not None
        assert reloaded.start_time == SERIES_WEEK4
        assert store.get_event(event.event_id).title == "Renamed clear"  # type: ignore[union-attr]

    async def test_editing_recurring_event_preserves_the_series_origin(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The draft is seeded with the *live occurrence's* start, which has long
        # since advanced past the series origin. Writing it back into the event
        # row would drag the origin forward on every edit until it no longer
        # records when the series began.
        event, _ = make_advanced_recurring_event(store)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=SERIES_WEEK4,
        )
        draft.title = "Renamed clear"
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        reloaded = store.get_event(event.event_id)
        assert reloaded is not None
        assert reloaded.title == "Renamed clear"
        assert reloaded.start_time == SERIES_ORIGIN

    async def test_rescheduling_a_series_shifts_the_origin_by_the_same_delta(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # Moving the occurrence an hour later moves the origin an hour later
        # too, so the origin keeps describing the same series rather than being
        # overwritten with the occurrence's absolute date.
        event, occurrence = make_advanced_recurring_event(store)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=SERIES_WEEK4,
        )
        new_start = SERIES_WEEK4 + timedelta(hours=1)
        draft.start_time = new_start
        draft.start_text = "01.27.2107 21:00"
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        rescheduled = store.get_occurrence(occurrence.occurrence_id)
        assert rescheduled is not None
        assert rescheduled.start_time == new_start
        reloaded = store.get_event(event.event_id)
        assert reloaded is not None
        assert reloaded.start_time == SERIES_ORIGIN + timedelta(hours=1)

    async def test_editing_date_reschedules_an_unposted_occurrence(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_advanced_recurring_event(store, posted=False)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        new_start = datetime(2107, 2, 3, 20, 0, tzinfo=UTC)
        draft.start_time = new_start
        draft.start_text = "02.03.2107 20:00"
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        # The as-yet-unposted occurrence must be rescheduled so the scheduler
        # posts it at the new time.
        reloaded = store.get_occurrence(occurrence.occurrence_id)
        assert reloaded is not None
        assert reloaded.start_time == new_start

    async def test_save_changes_ignores_a_racing_second_click(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.title = "First save"
        view = EventEditConfirmView(fake_bot, draft)
        first = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        first.edit_original_response = AsyncMock()

        await view.save_changes.callback(first)
        assert draft.edit_applied

        # A second click on the same (already-applied) draft must be a no-op.
        draft.title = "Second save"
        second = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        second.edit_original_response = AsyncMock()

        await view.save_changes.callback(second)

        assert store.get_event(event.event_id).title == "First save"  # type: ignore[union-attr]
        second.response.send_message.assert_awaited_once()
        assert (
            "already updated"
            in second.response.send_message.await_args.args[0]
        )

    async def test_channel_move_keeps_the_old_post_when_the_repost_fails(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = make_edit_event(
            store,
            channel_id=old_channel.id,
            ping_role_ids=(10,),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        posted = await post_occurrence(bot, event, occurrence)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.channel_id = new_channel.id
        new_channel.send_error = forbidden_error(50001)
        view = ChannelMoveConfirmView(bot, draft, old_channel.id)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.move.callback(interaction)

        # The move failed, so the only public post must survive in the old
        # channel and the stored channel must be put back to match it. Leaving
        # channel_id on the new channel would send the next scheduler refresh
        # looking for this message there, get NotFound and retire a live event.
        old_channel.partial_message.delete.assert_not_awaited()
        restored = store.get_event(event.event_id)
        assert restored is not None
        assert restored.channel_id == old_channel.id
        # Putting the channel back rewrites the whole row, so the rest of the
        # event - its ping roles included - must survive that write.
        assert restored.ping_role_ids == (10,)
        stored = store.get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        assert stored.message_id == posted.message_id
        assert stored.status is not EventStatus.OVER
        assert interaction.edit_original_response.await_args is not None
        content = interaction.edit_original_response.await_args.kwargs["content"]
        assert "stays in the current one" in content

    async def test_save_changes_refuses_an_event_that_started_during_preview(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The reported failure: shortening a running recurring event's duration
        # so that start + duration is already behind now. The refresh would
        # persist OVER without seeding the next occurrence the way the scheduler
        # does, which silently ends the series. Ongoing events are not editable.
        event, occurrence = make_ongoing_edit_event(store)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.duration_minutes = 1
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        # Nothing was written and the occurrence was not retired, so the
        # scheduler still owns the OVER transition and seeds the next occurrence.
        assert store.get_event(event.event_id).duration_minutes == 90  # type: ignore[union-attr]
        stored = store.get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        assert stored.status is not EventStatus.OVER
        assert store.get_event_occurrences(event.event_id) == [stored]
        channel.partial_message.edit.assert_not_awaited()
        assert interaction.edit_original_response.await_args is not None
        content = interaction.edit_original_response.await_args.kwargs["content"]
        assert "already started" in content
        assert "/event delete" in content

    def make_waitlisted_fractal(self, store: EventStore) -> Any:
        """A full healer seat with somebody waiting behind it."""
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="Deep Dive",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, FAR_FUTURE)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=11,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=EventRole.QUICKNESS_HEAL,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=12,
            role=EventRole.QUICKNESS_HEAL,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )
        return event, occurrence

    def make_category_change(self, fake_bot: Any, event: Any, occurrence: Any):
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.category = EventCategory.RAID
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()
        return view, interaction

    async def test_category_change_announces_a_check_the_reseat_lost(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event, occurrence = self.make_waitlisted_fractal(store)
        # 11 has left, so the check frees the healer seat 12 is waiting for.
        fake_bot.guild = FakeGuild({12: "User 12"})

        def refuse(*_args: Any, **_kwargs: Any) -> Any:
            raise SQLAlchemyError("boom")

        monkeypatch.setattr(
            "gw2bot.events.posting.rebalance_occurrence_roster",
            refuse,
        )
        view, interaction = self.make_category_change(
            fake_bot, event, occurrence
        )
        channel.thread.send.reset_mock()

        await view.save_changes.callback(interaction)

        promoted = store.get_signup(occurrence.occurrence_id, 12)
        assert promoted is not None
        assert not promoted.waitlisted
        # The re-seat failed, but the promotion the check made is committed,
        # and nothing after this would have said so - the channel is not
        # changing, so no re-post carries the update on.
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@12>" in channel.thread.send.await_args.args[0]

    async def test_category_change_survives_a_refused_occurrence_reread(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_waitlisted_fractal(store)
        fake_bot.guild = FakeGuild({12: "User 12"})
        real_get_occurrence = store.get_occurrence
        real_set_auto_signup = store.set_auto_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            # The prune switches a removed member's automatic sign-up off
            # last, so the next occurrence read is the one the rebalance
            # takes after the check.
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
        view, interaction = self.make_category_change(
            fake_bot, event, occurrence
        )
        channel.thread.send.reset_mock()

        await view.save_changes.callback(interaction)

        # The event row is already saved by then, so letting the read escape
        # would leave the commander on "Saving your changes" for good - and
        # lose the promotion the check had committed.
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@12>" in channel.thread.send.await_args.args[0]
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "Saving your changes" not in (kwargs.get("content") or "")

    async def test_category_change_reports_a_stale_post_when_a_read_fails(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_waitlisted_fractal(store)
        fake_bot.guild = FakeGuild({12: "User 12"})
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
        view, interaction = self.make_category_change(
            fake_bot, event, occurrence
        )

        await view.save_changes.callback(interaction)

        # The post is still carrying the old category, so saying the event
        # was updated would leave it that way. It is reported as stale and
        # marked for the scheduler to retry.
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "may be out of date" in kwargs["content"]
        stored = real_get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        assert stored.needs_refresh

    async def test_category_change_reseats_without_who_has_left(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border Push",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, FAR_FUTURE)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        for user_id in range(1, 8):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=False,
            )
        # 1 and 2 have left since the preview drew this roster. The channel is
        # not changing, so nothing else on this path asks the server.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (3, 4, 5, 6, 7)}
        )
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.category = EventCategory.FRACTAL
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        signups = store.get_signups(occurrence.occurrence_id)
        on_roster = [signup.discord_user_id for signup in signups]
        seated = [
            signup.discord_user_id
            for signup in signups
            if not signup.waitlisted
        ]
        # The fractal's three plain DPS seats go to members who can still see
        # the event (its fourth is held for a boon DPS); seating the two who
        # left would hold two of them for a squad they are not in, and leave
        # their automatic sign-up on.
        assert 1 not in on_roster
        assert 2 not in on_roster
        assert seated == [3, 4, 5]

    async def test_category_change_renders_the_event_as_it_was_saved_last(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border Push",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, FAR_FUTURE)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=1,
            role=None,
            assigned_role=None,
            flex_roles=(),
            waitlisted=False,
        )
        guild = FakeGuild({1: "User 1"})
        real_fetch = guild.fetch_member

        async def rename_the_event(user_id: int) -> Any:
            # Another leader saves the event while this edit's roster check
            # is asking Discord about every member.
            saved = store.get_event(event.event_id)
            assert saved is not None
            store.update_event(
                event_id=saved.event_id,
                category=saved.category,
                title="Renamed Mid-Check",
                description=saved.description,
                channel_id=saved.channel_id,
                leader_discord_id=saved.leader_discord_id,
                start_time=saved.start_time,
                duration_minutes=saved.duration_minutes,
                repeat_frequency=saved.repeat_frequency,
                repeat_days=saved.repeat_days,
            )
            return await real_fetch(user_id)

        guild.fetch_member = rename_the_event  # type: ignore[method-assign]
        fake_bot.guild = guild
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.category = EventCategory.FRACTAL
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        # The stored event is the other leader's by now, so rendering the
        # one this edit saved would leave the public post disagreeing with
        # the row nobody is going to correct.
        edit = channel.partial_message.edit.await_args
        assert edit is not None
        assert "Renamed Mid-Check" in edit.kwargs["embed"].title

    async def test_category_change_reseats_the_roster(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event = store.create_event(
            category=EventCategory.WVW,
            title="Border Push",
            description="Bring siege.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, FAR_FUTURE)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        # WvW has no roles, so every signup is stored without one.
        for user_id in range(1, 8):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=False,
            )
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.category = EventCategory.FRACTAL
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        signups = store.get_signups(occurrence.occurrence_id)
        admitted = [signup for signup in signups if not signup.waitlisted]
        waitlisted = [signup for signup in signups if signup.waitlisted]
        # A Fractal seats 1 healer and 4 DPS, one of them a boon DPS. Nobody
        # picked a role in WvW, so they all fall back to plain DPS: the first
        # three keep seats in sign-up order and the rest are waitlisted,
        # instead of seven role-less signups the capacity check would read as
        # an empty roster and keep admitting onto. The fourth DPS seat stays
        # open for the boon DPS the run still needs.
        assert [signup.discord_user_id for signup in admitted] == [1, 2, 3]
        assert len(waitlisted) == 4
        assert all(
            signup.assigned_role is EventRole.DPS for signup in admitted
        )
        # The role is materialised too, because waitlist promotion skips a
        # signup that has no role.
        assert all(signup.role is EventRole.DPS for signup in signups)
        assert all(signup.assigned_role is None for signup in waitlisted)

    async def test_failed_move_leaves_the_old_post_flagged_for_refresh(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = make_edit_event(store, channel_id=old_channel.id)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, occurrence)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        # A channel move bundled with a title change.
        draft.channel_id = new_channel.id
        draft.title = "Edited Title"
        new_channel.send_error = forbidden_error(50001)
        view = ChannelMoveConfirmView(bot, draft, old_channel.id)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.move.callback(interaction)

        # The move failed, but the title change is committed, so the surviving
        # post in the old channel is now stale. An edit does not change the
        # status, so the scheduler would skip it forever unless it is flagged.
        assert store.get_event(event.event_id).title == "Edited Title"  # type: ignore[union-attr]
        stale = store.get_occurrence(occurrence.occurrence_id)
        assert stale is not None
        assert stale.needs_refresh
        old_channel.partial_message.edit.assert_not_awaited()

        # The next maintenance pass re-renders it in place, in the channel it
        # actually lives in.
        await run_event_maintenance(bot, FAR_FUTURE - timedelta(hours=2))

        old_channel.partial_message.edit.assert_awaited()
        new_channel.partial_message.edit.assert_not_awaited()
        recovered = store.get_occurrence(occurrence.occurrence_id)
        assert recovered is not None
        assert not recovered.needs_refresh

    async def test_save_changes_reports_a_failed_message_refresh(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
        # refresh_occurrence_message absorbs this failure, marks the occurrence
        # dirty and returns instead of raising, so the edit flow must not report
        # the stale public message as successfully updated.
        channel.partial_message.edit = AsyncMock(
            side_effect=forbidden_error(50001)
        )
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.title = "Edited Title"
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        # The event row is still saved, and the occurrence is left dirty so the
        # scheduler retries it.
        assert store.get_event(event.event_id).title == "Edited Title"  # type: ignore[union-attr]
        stored = store.get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        assert stored.needs_refresh
        assert interaction.edit_original_response.await_args is not None
        content = interaction.edit_original_response.await_args.kwargs["content"]
        assert "could not be updated" in content
        assert "was updated" not in content

    async def test_save_changes_rejects_users_without_the_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.title = "Sneaky Edit"
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(message=ephemeral_message())

        await view.save_changes.callback(interaction)

        interaction.response.send_message.assert_awaited_once()
        assert store.get_event(event.event_id).title == "Original Title"  # type: ignore[union-attr]

    async def test_save_changes_prompts_before_moving_a_posted_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.channel_id = 5678
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )

        await view.save_changes.callback(interaction)

        interaction.response.edit_message.assert_awaited_once()
        assert interaction.response.edit_message.await_args is not None
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], ChannelMoveConfirmView)
        assert "delete" in kwargs["content"].lower()
        # Nothing is saved until the move is confirmed.
        assert store.get_event(event.event_id).channel_id == 1234  # type: ignore[union-attr]

    async def test_channel_move_confirm_reposts_to_the_new_channel(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = make_edit_event(store, channel_id=old_channel.id)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, occurrence)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.channel_id = new_channel.id
        view = ChannelMoveConfirmView(bot, draft, old_channel.id)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.move.callback(interaction)

        old_channel.partial_message.delete.assert_awaited_once()
        assert len(new_channel.sent) == 1
        updated = store.get_event(event.event_id)
        assert updated is not None
        assert updated.channel_id == new_channel.id
        assert interaction.edit_original_response.await_args is not None
        assert (
            "was updated"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_category_and_channel_move_pings_the_new_thread(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel(channel_id=1234, thread=FakeThread(777))
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = store.create_event(
            category=EventCategory.RAID,
            title="Wing run",
            description="Bring food.",
            channel_id=old_channel.id,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, occurrence)
        # Shrinking a raid to a fractal reseats the roster: the seated
        # Quickness DPS loses its boon slot and is flexed to plain DPS, so the
        # reseat produces a role change to announce.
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
            role=EventRole.QUICKNESS_DPS,
            assigned_role=EventRole.QUICKNESS_DPS,
            flex_roles=(),
            waitlisted=False,
        )
        for user_id in range(3, 6):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.channel_id = new_channel.id
        draft.category = EventCategory.FRACTAL
        view = ChannelMoveConfirmView(bot, draft, old_channel.id)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.move.callback(interaction)

        # The reseat ping must reach members in the new thread; the old thread
        # was deleted by the repost, so a ping sent there would vanish.
        new_channel.thread.send.assert_awaited_once()
        old_channel.thread.send.assert_not_awaited()
        send = new_channel.thread.send.await_args
        assert send is not None
        assert "<@2>" in send.args[0]

    async def test_channel_move_keep_reverts_and_returns_to_preview(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.channel_id = 5678
        view = ChannelMoveConfirmView(fake_bot, draft, 1234)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )

        await view.keep.callback(interaction)

        assert draft.channel_id == 1234
        interaction.response.edit_message.assert_awaited_once()
        assert interaction.response.edit_message.await_args is not None
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventEditConfirmView)


class TestDeleteCommand:
    async def test_delete_rejects_users_without_the_create_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_posted_edit_event(store)
        interaction = make_interaction()

        await cast(Any, group.delete.callback)(
            group, interaction, event.event_id
        )

        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        assert kwargs["ephemeral"] is True
        assert "view" not in kwargs
        # The event is untouched.
        assert store.get_event(event.event_id) is not None

    async def test_delete_rejects_unknown_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.delete.callback)(group, interaction, 999)

        interaction.response.send_message.assert_awaited_once()
        assert (
            "does not exist"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_delete_opens_confirmation_for_an_existing_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_posted_edit_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.delete.callback)(
            group, interaction, event.event_id
        )

        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventDeleteConfirmView)
        assert kwargs["ephemeral"] is True
        # Confirmation only; nothing is deleted yet.
        assert store.get_event(event.event_id) is not None


    async def test_delete_confirmation_names_the_runs_it_keeps(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _, _ = make_event_with_history(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.delete.callback)(
            group, interaction, event.event_id
        )

        content = interaction.response.send_message.await_args.args[0]
        assert "one finished run is kept" in content

    async def test_delete_confirmation_names_the_run_in_progress(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A run in progress is removed like any unfinished one, so the
        # confirmation must not read as sparing it.
        group = EventCommands(fake_bot)
        event, _ = make_ongoing_edit_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.delete.callback)(
            group, interaction, event.event_id
        )

        content = interaction.response.send_message.await_args.args[0]
        assert "every run that has not finished" in content
        assert "in progress" in content

    async def test_delete_confirmation_stays_quiet_without_history(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_posted_edit_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.delete.callback)(
            group, interaction, event.event_id
        )

        content = interaction.response.send_message.await_args.args[0]
        assert "finished run" not in content


class TestCancelCommand:
    async def test_cancel_rejects_users_without_the_create_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_advanced_recurring_event(store)
        interaction = make_interaction()

        await cast(Any, group.cancel.callback)(
            group, interaction, event.event_id
        )

        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        assert kwargs["ephemeral"] is True
        assert "view" not in kwargs
        # The occurrence is untouched.
        assert store.get_occurrence(occurrence.occurrence_id) is not None

    async def test_cancel_rejects_unknown_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.cancel.callback)(group, interaction, 999)

        interaction.response.send_message.assert_awaited_once()
        assert (
            "does not exist"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_cancel_opens_the_confirmation_for_a_repeating_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_advanced_recurring_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.cancel.callback)(
            group, interaction, event.event_id
        )

        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventCancelConfirmView)
        assert kwargs["ephemeral"] is True
        # The confirmation names the occurrence being called off, so nobody
        # cancels a run they were not looking at.
        content = interaction.response.send_message.await_args.args[0]
        starts_at = format_event_datetime(
            occurrence.start_time,
            ZoneInfo("UTC"),
        )
        assert starts_at in content
        # Confirmation only; nothing is cancelled yet.
        assert store.get_occurrence(occurrence.occurrence_id) is not None

    async def test_cancel_falls_back_to_deletion_for_a_one_off_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_posted_edit_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.cancel.callback)(
            group, interaction, event.event_id
        )

        # An event that does not repeat has nothing left after the run being
        # cancelled, so cancelling it is deleting it.
        kwargs = interaction.response.send_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventDeleteConfirmView)
        assert (
            "does not repeat"
            in interaction.response.send_message.await_args.args[0]
        )
        assert store.get_event(event.event_id) is not None
        assert store.get_occurrence(occurrence.occurrence_id) is not None

    async def test_cancel_rejects_a_series_without_an_upcoming_occurrence(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_advanced_recurring_event(store)
        store.set_occurrence_status(
            occurrence.occurrence_id,
            EventStatus.OVER,
        )
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.cancel.callback)(
            group, interaction, event.event_id
        )

        interaction.response.send_message.assert_awaited_once()
        assert (
            "no upcoming occurrence"
            in interaction.response.send_message.await_args.args[0]
        )


    async def test_cancel_refuses_a_one_off_event_that_has_already_run(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        started = datetime.now(UTC) - timedelta(hours=3)
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="One and done",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=started,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, started)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.cancel.callback)(
            group, interaction, event.event_id
        )

        # The run is behind us, so there is nothing to call off. Offering the
        # deletion here would erase a finished run's roster and post through a
        # command that only promised to cancel the next one.
        kwargs = interaction.response.send_message.await_args.kwargs
        assert "view" not in kwargs
        assert (
            "no upcoming occurrence"
            in interaction.response.send_message.await_args.args[0]
        )
        assert store.get_event(event.event_id) is not None


class TestCancelDeleteFallbackView:
    def _one_off_event(self, store: EventStore) -> Any:
        event = make_edit_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        return event, occurrence

    async def test_delete_is_refused_once_the_event_repeats(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self._one_off_event(store)
        view = EventDeleteConfirmView(fake_bot, event, only_while_final_run=True)
        # An edit gives the event a repeat while the confirmation sits open.
        store.update_event(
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
        )
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        # `/event cancel` never removes more than the next run of a repeating
        # event, so the reason this confirmation offered deletion is gone.
        assert store.get_event(event.event_id) is not None
        assert store.get_occurrence(occurrence.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()
        assert interaction.edit_original_response.await_args is not None
        assert (
            "repeats now"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_delete_still_removes_a_one_off_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self._one_off_event(store)
        view = EventDeleteConfirmView(fake_bot, event, only_while_final_run=True)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        assert store.get_event(event.event_id) is None
        assert store.get_occurrence(occurrence.occurrence_id) is None

    async def test_delete_is_refused_once_the_run_has_ended(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        started = datetime.now(UTC) - timedelta(hours=3)
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="One and done",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=started,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, started)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        view = EventDeleteConfirmView(fake_bot, event, only_while_final_run=True)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        # The run ended while the confirmation sat open, so this is history
        # now - `/event delete` removes it, `/event cancel` does not.
        assert store.get_event(event.event_id) is not None
        channel.partial_message.delete.assert_not_awaited()
        assert interaction.edit_original_response.await_args is not None
        assert (
            "already run"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_a_failed_acknowledgement_releases_the_guard(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, _ = self._one_off_event(store)
        view = EventDeleteConfirmView(fake_bot, event, only_while_final_run=True)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.response.edit_message = AsyncMock(
            side_effect=forbidden_error(50013)
        )

        with caplog.at_level("ERROR", logger="gw2bot.events.views"):
            await view.delete.callback(interaction)

        # Nothing was deleted, and the confirmation still carries its buttons,
        # so a guard left set would refuse every retry until it timed out.
        assert store.get_event(event.event_id) is not None
        assert not view._deleting
        assert "Could not acknowledge an event deletion" in caplog.text
        assert event.title not in caplog.text

    async def test_declining_the_deletion_is_logged(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, _ = self._one_off_event(store)
        view = EventDeleteConfirmView(fake_bot, event, only_while_final_run=True)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )

        with caplog.at_level("DEBUG"):
            await view.keep.callback(interaction)

        # Declining is a decision the workflow's trail has to carry too.
        assert "Event deletion declined" in caplog.text
        assert f"event_id={event.event_id}" in caplog.text
        assert event.title not in caplog.text


class TestEventCancelConfirmView:
    async def test_cancel_removes_the_occurrence_and_posts_the_next_one(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.cancel_occurrence.callback(interaction)

        assert store.get_occurrence(occurrence.occurrence_id) is None
        assert store.get_signups(occurrence.occurrence_id) == []
        assert store.get_event(event.event_id) is not None
        channel.partial_message.delete.assert_awaited_once()
        next_start = next_occurrence_start(
            event.repeat_frequency,
            event.repeat_days,
            occurrence.start_time,
            ZoneInfo("UTC"),
        )
        successor = store.get_event_occurrences(event.event_id)[0]
        assert successor.start_time == next_start
        assert successor.message_id is not None
        assert interaction.edit_original_response.await_args is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "continues on" in content
        assert format_event_datetime(next_start, ZoneInfo("UTC")) in content

    async def test_cancel_reports_a_next_occurrence_that_cannot_be_posted(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        channel.send_error = forbidden_error(50013)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.cancel_occurrence.callback(interaction)

        assert store.get_occurrence(occurrence.occurrence_id) is None
        assert interaction.edit_original_response.await_args is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "could not be posted" in content

    async def test_cancel_rejects_users_without_the_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(message=ephemeral_message())

        await view.cancel_occurrence.callback(interaction)

        interaction.response.send_message.assert_awaited_once()
        assert store.get_occurrence(occurrence.occurrence_id) is not None

    async def test_cancel_ignores_a_racing_second_click(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        first = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        first.edit_original_response = AsyncMock()

        await view.cancel_occurrence.callback(first)
        assert view._cancelling

        second = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        await view.cancel_occurrence.callback(second)

        second.response.send_message.assert_awaited_once()
        assert (
            "already being cancelled"
            in second.response.send_message.await_args.args[0]
        )

    async def test_a_store_failure_keeps_the_occurrence(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        store.delete_occurrence = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.cancel_occurrence.callback(interaction)

        assert store.get_occurrence(occurrence.occurrence_id) is not None
        assert interaction.edit_original_response.await_args is not None
        assert (
            "could not be cancelled"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )
        # The guard is released so the commander can try the same button again.
        assert not view._cancelling

    async def test_keep_leaves_the_occurrence_alone(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )

        await view.keep.callback(interaction)

        assert store.get_occurrence(occurrence.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()
        assert (
            "not cancelled"
            in interaction.response.edit_message.await_args.kwargs["content"]
        )

    async def test_cancel_reports_a_run_that_is_already_gone(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        # The event is deleted while the confirmation sits open.
        store.delete_event(event.event_id)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.cancel_occurrence.callback(interaction)

        # Cancelling from the stale copies would seed an occurrence for an
        # event that is not there any more.
        assert store.get_event_occurrences(event.event_id) == []
        assert interaction.edit_original_response.await_args is not None
        assert (
            "no longer there"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_cancel_rejects_an_occurrence_that_has_already_run(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A confirmation opened just before the run ends and answered after it.
        started = datetime.now(UTC) - timedelta(hours=3)
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="Weekly clear",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=started,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(0,),
        )
        occurrence = store.create_occurrence(event.event_id, started)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        stored = store.get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        view = EventCancelConfirmView(fake_bot, event, stored)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.cancel_occurrence.callback(interaction)

        # The run already happened, so its roster and post are history rather
        # than something to call off. A series that keeps its occurrences still
        # has the row, which is why the status alone is not enough to tell.
        assert store.get_occurrence(occurrence.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()
        assert interaction.edit_original_response.await_args is not None
        assert (
            "already run"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_cancel_rechecks_the_run_after_acknowledging_the_click(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        async def retire_the_run(*args: Any, **kwargs: Any) -> None:
            # The run ends inside the round-trip the acknowledgement costs.
            store.set_occurrence_status(
                occurrence.occurrence_id,
                EventStatus.OVER,
            )

        interaction.response.edit_message = AsyncMock(
            side_effect=retire_the_run
        )

        await view.cancel_occurrence.callback(interaction)

        # The guards run after the acknowledgement, so they see the run as it
        # is when the cancellation would act on it rather than as it was when
        # the click arrived.
        assert store.get_occurrence(occurrence.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()
        assert interaction.edit_original_response.await_args is not None
        assert (
            "already run"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_cancel_rejects_an_event_that_no_longer_repeats(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        # An edit turns the series into a one-off while the confirmation sits
        # open, so the run being cancelled is now all there is of the event.
        store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.cancel_occurrence.callback(interaction)

        # Cancelling would delete the only occurrence and seed nothing, leaving
        # an event no occurrence-based lookup can reach.
        assert store.get_occurrence(occurrence.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()
        assert interaction.edit_original_response.await_args is not None
        assert (
            "no longer repeats"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_keeping_the_occurrence_is_logged(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )

        with caplog.at_level("DEBUG"):
            await view.keep.callback(interaction)

        # Declining is a decision the workflow's trail has to carry too.
        assert "Event cancel declined" in caplog.text
        assert f"occurrence_id={occurrence.occurrence_id}" in caplog.text
        assert event.title not in caplog.text

    async def test_a_failed_acknowledgement_releases_the_guard(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.response.edit_message = AsyncMock(
            side_effect=forbidden_error(50013)
        )

        with caplog.at_level("ERROR", logger="gw2bot.events.views"):
            await view.cancel_occurrence.callback(interaction)

        # The occurrence is untouched and the buttons are still there, so the
        # commander has to be able to click again.
        assert store.get_occurrence(occurrence.occurrence_id) is not None
        assert not view._cancelling
        assert "Could not acknowledge an event cancellation" in caplog.text
        assert event.title not in caplog.text

    async def test_a_failed_result_message_is_logged_without_its_body(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock(
            side_effect=forbidden_error(50013)
        )

        with caplog.at_level("ERROR", logger="gw2bot.events.views"):
            await view.cancel_occurrence.callback(interaction)

        # The cancellation itself went through; only its wording was lost. It
        # must not escape into discord.py's handler, which logs the exception
        # text - Discord's raw response body - rather than an error type.
        assert store.get_occurrence(occurrence.occurrence_id) is None
        assert "Could not report the event cancellation result" in caplog.text
        assert "error_type=Forbidden" in caplog.text
        assert event.title not in caplog.text

    async def test_a_failed_revalidation_is_reported(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        store.get_event = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        with caplog.at_level("ERROR", logger="gw2bot.events.views"):
            await view.cancel_occurrence.callback(interaction)

        # The buttons went with the acknowledgement, so a commander left on
        # "Cancelling the occurrence…" has no way to tell it never happened.
        assert not view._cancelling
        assert "Could not re-read an event before cancelling" in caplog.text
        assert interaction.edit_original_response.await_args is not None
        assert (
            "could not be cancelled"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_a_failed_decline_message_is_logged_without_its_body(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.response.edit_message = AsyncMock(
            side_effect=forbidden_error(50013)
        )

        with caplog.at_level("DEBUG", logger="gw2bot.events.views"):
            await view.keep.callback(interaction)

        # Nothing changed, but the failure must not escape into discord.py's
        # handler, which logs the exception text - Discord's response body.
        assert store.get_occurrence(occurrence.occurrence_id) is not None
        assert "Event cancel declined" in caplog.text
        assert "Could not answer a declined event cancellation" in caplog.text
        assert "error_type=Forbidden" in caplog.text
        assert event.title not in caplog.text

    def test_the_result_names_a_successor_nothing_will_post(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        successor = store.create_occurrence(
            event.event_id,
            occurrence.start_time + timedelta(days=7),
        )

        content = view._result_message(
            OccurrenceCancellation(
                successor=successor,
                successor_posted=False,
                retry_pending=False,
            )
        )

        # Nothing will post that run, so the message must say so - and the
        # alternative it offers has to name its cost, because cancelling again
        # deletes the run rather than restoring it.
        assert "could not be recorded" in content
        assert "nothing will post it on its own" in content
        assert "skip that run" in content
        assert "retried automatically" not in content

    async def test_a_duplicate_cancellation_click_is_logged(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = make_posted_recurring_event(store)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        first = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        first.edit_original_response = AsyncMock()
        await view.cancel_occurrence.callback(first)
        second = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )

        with caplog.at_level("DEBUG"):
            await view.cancel_occurrence.callback(second)

        # A skip is a decision the workflow's trail has to carry.
        assert "Skipped a duplicate event cancellation click" in caplog.text
        assert f"occurrence_id={occurrence.occurrence_id}" in caplog.text

    async def test_cancel_logging_keeps_the_event_out_of_the_log(
        self,
        fake_bot: Any,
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
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        stored = store.get_occurrence(occurrence.occurrence_id)
        assert stored is not None
        group = EventCommands(fake_bot)
        command_interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
        )
        view = EventCancelConfirmView(fake_bot, event, stored)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        with caplog.at_level("DEBUG"):
            await cast(Any, group.cancel.callback)(
                group, command_interaction, event.event_id
            )
            await view.cancel_occurrence.callback(interaction)

        # Both the confirmation and the result name the event, so neither may
        # reach the log.
        assert title not in caplog.text
        assert description not in caplog.text
        # The workflow still has to be traceable end to end.
        assert "Event cancel command invoked" in caplog.text
        assert "Event cancel confirmation opened" in caplog.text
        assert "Cancelled event occurrence" in caplog.text
        assert "Cancelled event occurrence from confirmation" in caplog.text
        assert "Posted event occurrence" in caplog.text


class TestRemindCommand:
    @staticmethod
    def _seat(store: EventStore, occurrence_id: int, user_id: int) -> None:
        store.add_signup(
            occurrence_id=occurrence_id,
            discord_user_id=user_id,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )

    async def test_remind_rejects_users_without_the_create_role(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_posted_edit_event(store)
        self._seat(store, occurrence.occurrence_id, 11)
        interaction = make_interaction()

        await cast(Any, group.remind.callback)(
            group, interaction, event.event_id
        )

        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        assert kwargs["ephemeral"] is True
        channel.thread.send.assert_not_awaited()

    async def test_remind_rejects_unknown_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.remind.callback)(group, interaction, 999)

        interaction.response.send_message.assert_awaited_once()
        assert (
            "does not exist"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_remind_rejects_a_finished_event(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_posted_edit_event(store)
        self._seat(store, occurrence.occurrence_id, 11)
        store.set_occurrence_status(
            occurrence.occurrence_id,
            EventStatus.OVER,
        )
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.remind.callback)(
            group, interaction, event.event_id
        )

        assert (
            "is over"
            in interaction.response.send_message.await_args.args[0]
        )
        channel.thread.send.assert_not_awaited()

    async def test_remind_rejects_an_event_nobody_signed_up_for(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_posted_edit_event(store)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.remind.callback)(
            group, interaction, event.event_id
        )

        assert (
            "Nobody is signed up"
            in interaction.response.send_message.await_args.args[0]
        )
        channel.thread.send.assert_not_awaited()

    async def test_remind_rejects_an_event_without_a_thread(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event = make_edit_event(store)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        self._seat(store, occurrence.occurrence_id, 11)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.remind.callback)(
            group, interaction, event.event_id
        )

        assert (
            "no thread or forum post"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_remind_pings_the_roster_in_the_thread(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_posted_edit_event(store)
        self._seat(store, occurrence.occurrence_id, 11)
        self._seat(store, occurrence.occurrence_id, 22)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.remind.callback)(
            group, interaction, event.event_id
        )

        channel.thread.send.assert_awaited_once()
        call = channel.thread.send.await_args
        assert call is not None
        assert call.args[0] == (
            "<@11> <@22>: Original Title starts "
            f"<t:{int(FAR_FUTURE.timestamp())}:R>"
        )
        # The title is author-written text in the same message, so the ping
        # names its audience instead of letting Discord parse the title.
        allowed = call.kwargs["allowed_mentions"]
        assert allowed.everyone is False
        assert allowed.roles is False
        assert [mention.id for mention in allowed.users] == [11, 22]
        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        assert "2 member(s)" in interaction.followup.send.await_args.args[0]

    async def test_remind_refuses_an_occurrence_that_just_ended(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # An occurrence that has run its course still reads as ONGOING until a
        # maintenance pass persists OVER. Reminding its roster would announce an
        # event that is already behind them, so the end is judged on the clock.
        group = EventCommands(fake_bot)
        event, occurrence = make_ongoing_edit_event(store)
        store.set_occurrence_start_time(
            occurrence.occurrence_id,
            datetime.now(UTC) - timedelta(minutes=event.duration_minutes + 5),
        )
        self._seat(store, occurrence.occurrence_id, 11)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.remind.callback)(
            group, interaction, event.event_id
        )

        assert (
            "is over"
            in interaction.response.send_message.await_args.args[0]
        )
        channel.thread.send.assert_not_awaited()

    async def test_remind_does_not_consume_the_automatic_reminders(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_posted_edit_event(store)
        self._seat(store, occurrence.occurrence_id, 11)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.remind.callback)(
            group, interaction, event.event_id
        )

        assert (
            store.get_handled_reminder_offsets(occurrence.occurrence_id)
            == set()
        )

    async def test_remind_reports_a_failed_ping(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_posted_edit_event(store)
        self._seat(store, occurrence.occurrence_id, 11)
        channel.thread.send = AsyncMock(side_effect=forbidden_error(50013))
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.remind.callback)(
            group, interaction, event.event_id
        )

        interaction.followup.send.assert_awaited_once()
        assert (
            "could not be sent"
            in interaction.followup.send.await_args.args[0]
        )


class TestEventDeleteConfirmView:
    async def test_delete_removes_event_rows_and_message(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        assert store.get_event(event.event_id) is None
        assert store.get_occurrence(occurrence.occurrence_id) is None
        assert store.get_signups(occurrence.occurrence_id) == []
        channel.partial_message.delete.assert_awaited_once()
        assert interaction.edit_original_response.await_args is not None
        assert (
            "was deleted"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_delete_keeps_the_runs_the_event_has_put_on(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, finished, upcoming = make_event_with_history(store)
        assert upcoming is not None
        for occurrence_id in (
            finished.occurrence_id,
            upcoming.occurrence_id,
        ):
            store.add_signup(
                occurrence_id=occurrence_id,
                discord_user_id=11,
                role=EventRole.DPS,
                assigned_role=EventRole.DPS,
                flex_roles=(),
                waitlisted=False,
            )
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        # Last week's run is history: its row, its roster and its post stand,
        # and the event row stands with them so the calendar can still show
        # it. Only the run still to come is called off.
        assert store.get_event(event.event_id) is not None
        assert store.get_occurrence(finished.occurrence_id) is not None
        assert [
            signup.discord_user_id
            for signup in store.get_signups(finished.occurrence_id)
        ] == [11]
        assert store.get_occurrence(upcoming.occurrence_id) is None
        assert store.get_signups(upcoming.occurrence_id) == []
        channel.partial_message.delete.assert_awaited_once()
        assert interaction.edit_original_response.await_args is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "was deleted" in content
        assert "one finished run was kept" in content

    async def test_delete_stops_a_kept_run_from_restarting_the_series(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The kept run's refresh had been failing, so it is still stored as
        # open. Left that way, the next maintenance pass would take it
        # through OVER and seed the next occurrence of a deleted series.
        event, finished, _ = make_event_with_history(
            store,
            finished_status=EventStatus.OPEN,
            upcoming=False,
        )
        store.set_occurrence_needs_refresh(finished.occurrence_id, True)
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)
        await run_event_maintenance(fake_bot, datetime.now(UTC))

        retired = store.get_occurrence(finished.occurrence_id)
        assert retired is not None
        assert retired.status is EventStatus.OVER
        assert [
            occurrence.occurrence_id
            for occurrence in store.get_event_occurrences(event.event_id)
        ] == [finished.occurrence_id]
        # Nothing offers the event any more either, so it cannot be edited,
        # reminded or projected onto the calendar.
        assert store.get_active_events() == []

    async def test_delete_removes_a_pending_run_it_cannot_keep(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A run that never reached a message has no post to keep, and one left
        # behind would be posted by the next maintenance pass - a fresh
        # message for an event that has just been deleted.
        event, finished, _ = make_event_with_history(store, upcoming=False)
        pending = store.create_occurrence(
            event.event_id,
            datetime.now(UTC) + timedelta(days=1),
        )
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)
        await run_event_maintenance(fake_bot, datetime.now(UTC))

        assert store.get_occurrence(pending.occurrence_id) is None
        assert store.get_occurrence(finished.occurrence_id) is not None
        assert channel.sent == []

    async def test_deletion_console_logs_redact_secrets(
        self,
        fake_bot: Any,
        store: EventStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Deletion logs along three new paths - the split, the retirement and
        # the view's own report - so it gets its own proof that none of them
        # puts the event's content on the console. The commander's id is
        # registered as well: it is a value these lines do emit, so seeing it
        # redacted pins the assertion to this workflow rather than to some
        # other line in the run.
        event, finished, upcoming = make_event_with_history(store)
        assert upcoming is not None
        secret = str(EVENT_LOG_USER_ID)
        event = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title="SECRET EVENT TITLE",
            description="SECRET EVENT DESCRIPTION",
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.user = SimpleNamespace(
            id=EVENT_LOG_USER_ID,
            roles=[SimpleNamespace(id=EVENT_CREATE_ROLE_ID)],
        )
        interaction.edit_original_response = AsyncMock()
        root_logger = logging.getLogger()
        app_logger = logging.getLogger("gw2bot")
        previous_handlers = list(root_logger.handlers)
        previous_root_level = root_logger.level
        previous_app_level = app_logger.level
        try:
            configure_logging(True, SecretRegistry((secret,)))

            await view.delete.callback(interaction)

            console = capsys.readouterr().err
        finally:
            for handler in list(root_logger.handlers):
                root_logger.removeHandler(handler)
                handler.close()
            for handler in previous_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(previous_root_level)
            app_logger.setLevel(previous_app_level)

        # The workflow ran and reported itself on the console.
        assert store.get_occurrence(finished.occurrence_id) is not None
        assert "Split an event's runs for deletion" in console
        assert "Retired event, keeping the runs it has finished" in console
        assert "Deleted event" in console
        # The formatter is in these log calls' path: the one registered value
        # they emit comes out redacted.
        assert "user_id=[REDACTED]" in console
        assert secret not in console
        # And nothing of the event itself reaches them.
        assert "SECRET EVENT TITLE" not in console
        assert "SECRET EVENT DESCRIPTION" not in console

    async def test_delete_splits_on_the_event_as_it_now_stands(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The confirmation can sit open while an edit lands, and the duration
        # is what decides whether a run has finished. Judged by the snapshot
        # this view was opened with, the run below ended a minute ago and
        # would be kept as history - posted, and marked OVER on a series that
        # is about to start.
        started = datetime.now(UTC) - timedelta(minutes=2)
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="Extended",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=started,
            duration_minutes=1,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, started)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        view = EventDeleteConfirmView(fake_bot, event)
        store.update_event(
            event_id=event.event_id,
            category=event.category,
            title=event.title,
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=180,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        # Under the event as it stands the run has not finished, so it is
        # called off with the rest of the event rather than kept.
        assert store.get_event(event.event_id) is None
        assert store.get_occurrence(occurrence.occurrence_id) is None
        channel.partial_message.delete.assert_awaited_once()

    async def test_delete_shows_a_kept_run_as_finished(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A run that ended in the last minute is kept, but no maintenance
        # pass has caught up with its end: its post still advertises itself as
        # open. Retiring the row takes it out of that pass for good, so the
        # deletion is the last chance to render it.
        event, finished, upcoming = make_event_with_history(
            store,
            finished_status=EventStatus.OPEN,
        )
        assert upcoming is not None
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        assert store.get_occurrence(finished.occurrence_id) is not None
        channel.partial_message.edit.assert_awaited_once()
        embed = channel.partial_message.edit.await_args.kwargs["embed"]
        assert embed.color is not None
        assert embed.color.value == STATUS_COLORS[EventStatus.OVER]
        # The thread name carries the status too.
        renamed = channel.thread.edit.await_args
        assert renamed is not None
        assert "⚫" in renamed.kwargs["name"]

    async def test_delete_leaves_an_already_finished_post_alone(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A run whose end a maintenance pass already rendered needs nothing:
        # its post says what it should, and editing it again would be an
        # avoidable call against a message the deletion is keeping as it is.
        event, _, upcoming = make_event_with_history(store)
        assert upcoming is not None
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        channel.partial_message.edit.assert_not_awaited()

    async def test_a_retired_event_cannot_be_edited_from_a_stale_preview(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The preview was opened while the series was live and the deletion
        # landed before Save changes. The event row survives for the runs it
        # keeps, so the save's own existence check passes - and rewriting the
        # title now would change what the calendar shows for runs that already
        # happened, under posts that nothing refreshes again.
        event, finished, upcoming = make_event_with_history(store)
        assert upcoming is not None
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=upcoming.start_time,
        )
        draft.title = "Renamed after the fact"
        view = EventEditConfirmView(fake_bot, draft)
        store.retire_event(event.event_id, [upcoming.occurrence_id])
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        stored = store.get_event(event.event_id)
        assert stored is not None
        assert stored.title == event.title
        reported = interaction.edit_original_response.await_args
        assert reported is not None
        assert "no runs left" in reported.kwargs["content"]
        assert store.get_occurrence(finished.occurrence_id) is not None

    async def test_retired_series_console_logs_redact_secrets(
        self,
        fake_bot: Any,
        store: EventStore,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The paths a retired series takes afterwards log their own skips -
        # the settings panel offering nothing, and a prompt answered too late
        # - so they get the same proof that no event content reaches the
        # console. The member's id is registered as well: it is a value these
        # lines do emit, so seeing it redacted pins the assertion to them.
        event, finished, upcoming = make_event_with_history(store)
        assert upcoming is not None
        event = store.update_event(
            event_id=event.event_id,
            category=event.category,
            title="SECRET EVENT TITLE",
            description="SECRET EVENT DESCRIPTION",
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )
        store.retire_event(event.event_id, [upcoming.occurrence_id])
        kept = store.get_occurrence(finished.occurrence_id)
        assert kept is not None
        secret = str(EVENT_LOG_USER_ID)
        flow = SignupFlow(fake_bot, event, kept, EVENT_LOG_USER_ID)
        flow.role = EventRole.DPS
        root_logger = logging.getLogger()
        app_logger = logging.getLogger("gw2bot")
        previous_handlers = list(root_logger.handlers)
        previous_root_level = root_logger.level
        previous_app_level = app_logger.level
        try:
            configure_logging(True, SecretRegistry((secret,)))

            SignupSettingsView(fake_bot, event, kept, EVENT_LOG_USER_ID)
            assert not flow.series_has_runs_left()

            console = capsys.readouterr().err
        finally:
            for handler in list(root_logger.handlers):
                root_logger.removeHandler(handler)
                handler.close()
            for handler in previous_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(previous_root_level)
            app_logger.setLevel(previous_app_level)

        assert "Offering no sign-up settings for a series with no runs" in (
            console
        )
        assert "Skipped a signup choice for a series with no runs left" in (
            console
        )
        assert "user_id=[REDACTED]" in console
        assert secret not in console
        assert "SECRET EVENT TITLE" not in console
        assert "SECRET EVENT DESCRIPTION" not in console

    async def test_delete_rejects_users_without_the_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = make_interaction(message=ephemeral_message())

        await view.delete.callback(interaction)

        interaction.response.send_message.assert_awaited_once()
        assert store.get_event(event.event_id) is not None

    async def test_delete_ignores_a_racing_second_click(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        view = EventDeleteConfirmView(fake_bot, event)
        first = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        first.edit_original_response = AsyncMock()

        await view.delete.callback(first)
        assert view._deleting

        second = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        await view.delete.callback(second)

        second.response.send_message.assert_awaited_once()
        assert (
            "already being deleted"
            in second.response.send_message.await_args.args[0]
        )

    async def test_keep_cancels_without_deleting(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )

        await view.keep.callback(interaction)

        assert store.get_event(event.event_id) is not None
        interaction.response.edit_message.assert_awaited_once()
        assert (
            "not deleted"
            in interaction.response.edit_message.await_args.kwargs["content"]
        )


def picked_users(*discord_user_ids: int) -> list[int]:
    # The roster picker hands back the ids it put in its option values.
    return list(discord_user_ids)


def select_option_values(view: RemoveSignupsView) -> list[str]:
    select = next(
        item
        for item in view.children
        if isinstance(item, RemoveSignupsSelect)
    )
    return [option.value for option in select.options]


def nav_button(view: RemoveSignupsView, label: str) -> Any:
    return next(
        item
        for item in view.children
        if isinstance(item, discord.ui.Button) and item.label == label
    )


def _audit_fields(embed: discord.Embed) -> dict[str, str]:
    return {
        (field.name or "").split(" ", 1)[1]: field.value or ""
        for field in embed.fields
    }


def _epoch_text(value: datetime) -> str:
    return f"<t:{int(value.timestamp())}:f>"


class TestEventAuditLines:
    """Creating, editing and deleting an event each leave a line behind."""

    def make_commander(self) -> Any:
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def test_posting_an_event_records_it(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        draft = make_complete_draft()
        view = EventConfirmView(fake_bot, draft)

        await press_post(view, self.make_commander())

        assert len(fake_bot.notifications) == 1
        content, embeds = fake_bot.notifications[0]
        assert content == "<@42> created event **1**."
        (embed,) = embeds
        assert embed.author.name == "Created"
        assert "Kitty Cleanup" in (embed.title or "")
        assert embed.description == "Bring food."
        assert embed.footer.text == "eventID: 1"
        fields = _audit_fields(embed)
        assert fields["Channel"] == "<#1234>"
        assert fields["Leader"] == "<@42>"
        assert fields["Date & Time"] == _epoch_text(
            datetime(2107, 1, 30, 20, 0, tzinfo=UTC)
        )

    async def test_an_event_that_never_went_up_is_not_recorded(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        channel.send_error = forbidden_error(50001)
        view = EventConfirmView(fake_bot, make_complete_draft())

        await press_post(view, self.make_commander())

        # The failed post took its rows with it, so there is no event to
        # record.
        assert store.get_event(1) is None
        assert fake_bot.notifications == []

    async def test_an_event_that_could_not_be_saved_is_not_recorded(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        store.create_event = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )
        view = EventConfirmView(fake_bot, make_complete_draft())

        await press_post(view, self.make_commander())

        assert fake_bot.notifications == []

    async def test_saving_an_edit_records_the_event_before_and_after(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        draft.title = "SECRET EDITED TITLE"
        draft.duration_minutes = 120
        view = EventEditConfirmView(fake_bot, draft)

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            await view.save_changes.callback(self.make_commander())

        assert len(fake_bot.notifications) == 1
        content, embeds = fake_bot.notifications[0]
        assert content == (
            f"<@42> edited event **{event.event_id}**. "
            "Changed: Title, Duration."
        )
        before, after = embeds
        assert before.author.name == "Before"
        assert "Original Title" in (before.title or "")
        assert after.author.name == "After"
        assert "SECRET EDITED TITLE" in (after.title or "")
        assert _audit_fields(before)["Duration"] != (
            _audit_fields(after)["Duration"]
        )
        assert (
            f"Sending event audit line; action=edited "
            f"event_id={event.event_id} embeds=2"
        ) in caplog.text
        assert "delivered=True" in caplog.text
        assert "SECRET EDITED TITLE" not in caplog.text

    async def test_an_edit_of_a_series_shows_the_run_it_moved(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The series' own start is its origin, weeks behind the run the
        # commander moved; the line shows that run, before and after.
        event, _ = make_advanced_recurring_event(store)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=SERIES_WEEK4,
        )
        moved = SERIES_WEEK4 + timedelta(hours=1)
        draft.start_time = moved
        draft.start_text = "01.27.2107 21:00"
        view = EventEditConfirmView(fake_bot, draft)

        await view.save_changes.callback(self.make_commander())

        content, (before, after) = fake_bot.notifications[0]
        assert content.endswith("Changed: Date & Time.")
        assert _audit_fields(before)["Date & Time"] == _epoch_text(
            SERIES_WEEK4
        )
        assert _audit_fields(after)["Date & Time"] == _epoch_text(moved)

    async def test_a_failed_move_is_recorded_in_the_channel_it_stayed_in(
        self,
        store: EventStore,
    ) -> None:
        old_channel = FakeChannel()
        new_channel = FakeChannel(channel_id=5678, thread=FakeThread(888))
        bot = cast(Any, FakeBot(store, old_channel))
        bot._channels[new_channel.id] = new_channel
        bot._channels[new_channel.thread.id] = new_channel.thread
        event = make_edit_event(store, channel_id=old_channel.id)
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        await post_occurrence(bot, event, occurrence)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.channel_id = new_channel.id
        new_channel.send_error = forbidden_error(50001)
        view = ChannelMoveConfirmView(bot, draft, old_channel.id)

        await view.move.callback(self.make_commander())

        # The move was put back, so the line says what is stored: the event
        # never left its channel.
        content, (_, after) = bot.notifications[0]
        assert content == (
            f"<@42> saved event **{event.event_id}** without changing "
            "anything."
        )
        assert _audit_fields(after)["Channel"] == f"<#{old_channel.id}>"

    async def test_a_refused_edit_is_not_recorded(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_ongoing_edit_event(store)
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        draft.title = "Too late"
        view = EventEditConfirmView(fake_bot, draft)

        await view.save_changes.callback(self.make_commander())

        assert store.get_event(event.event_id).title == "Ongoing Title"  # type: ignore[union-attr]
        assert fake_bot.notifications == []

    async def test_deleting_an_event_records_it_as_it_was(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
        view = EventDeleteConfirmView(fake_bot, event)

        await view.delete.callback(self.make_commander())

        assert store.get_event(event.event_id) is None
        content, (embed,) = fake_bot.notifications[0]
        assert content == f"<@42> deleted event **{event.event_id}**."
        assert embed.author.name == "Deleted"
        assert "Original Title" in (embed.title or "")
        assert embed.description == "Original description."
        assert _audit_fields(embed)["Date & Time"] == _epoch_text(
            occurrence.start_time
        )

    async def test_deleting_a_series_records_the_run_it_called_off(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _, upcoming = make_event_with_history(store)
        assert upcoming is not None
        view = EventDeleteConfirmView(fake_bot, event)

        await view.delete.callback(self.make_commander())

        content, (embed,) = fake_bot.notifications[0]
        assert content == (
            f"<@42> deleted event **{event.event_id}**. Its one finished run "
            "was kept."
        )
        assert _audit_fields(embed)["Date & Time"] == _epoch_text(
            upcoming.start_time
        )

    async def test_the_details_recorded_are_the_ones_it_was_deleted_with(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        view = EventDeleteConfirmView(fake_bot, event)
        # Edited while the confirmation sat open.
        store.update_event(
            event_id=event.event_id,
            category=event.category,
            title="Renamed meanwhile",
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
        )

        await view.delete.callback(self.make_commander())

        _, (embed,) = fake_bot.notifications[0]
        assert "Renamed meanwhile" in (embed.title or "")

    async def test_an_event_already_gone_is_not_recorded_again(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        view = EventDeleteConfirmView(fake_bot, event)
        store.delete_event(event.event_id)

        await view.delete.callback(self.make_commander())

        assert fake_bot.notifications == []

    async def test_a_failed_deletion_is_not_recorded(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        store.delete_event = MagicMock(  # type: ignore[method-assign]
            side_effect=SQLAlchemyError("boom")
        )
        view = EventDeleteConfirmView(fake_bot, event)

        await view.delete.callback(self.make_commander())

        assert fake_bot.notifications == []

    async def test_an_undelivered_line_does_not_undo_the_change(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        fake_bot.send_notification = AsyncMock(return_value=False)
        event, _ = make_posted_edit_event(store)
        view = EventDeleteConfirmView(fake_bot, event)
        interaction = self.make_commander()

        await view.delete.callback(interaction)

        fake_bot.send_notification.assert_awaited_once()
        assert store.get_event(event.event_id) is None
        assert interaction.edit_original_response.await_args is not None
        assert "was deleted" in (
            interaction.edit_original_response.await_args.kwargs["content"]
        )


class TestRemoveSignups:
    def make_repeating_roster(self, store: EventStore) -> Any:
        # Same roster as make_full_roster, on a series that has a next
        # occurrence for automatic sign-up to act on.
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="Original Title",
            description="Original description.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        self.seat_roster(store, occurrence)
        return event, occurrence

    def seat_roster(self, store: EventStore, occurrence: Any) -> None:
        assignments = [
            (1, EventRole.QUICKNESS_HEAL, False),
            (2, EventRole.DPS, False),
            (3, EventRole.DPS, False),
            (4, EventRole.DPS, False),
            (5, EventRole.DPS, False),
            (6, EventRole.DPS, True),
        ]
        for user_id, role, waitlisted in assignments:
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=role,
                assigned_role=None if waitlisted else role,
                flex_roles=(),
                waitlisted=waitlisted,
            )

    def make_full_roster(self, store: EventStore) -> Any:
        # Fractal capacity is 1 healer and 4 DPS, one of each bringing a
        # boon, so this roster is full and user 6 lands on the waitlist
        # behind it.
        event, occurrence = make_posted_edit_event(store)
        assignments = [
            (1, EventRole.QUICKNESS_HEAL, False),
            (2, EventRole.DPS, False),
            (3, EventRole.DPS, False),
            (4, EventRole.ALACRITY_DPS, False),
            (5, EventRole.DPS, False),
            (6, EventRole.DPS, True),
        ]
        for user_id, role, waitlisted in assignments:
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=role,
                assigned_role=None if waitlisted else role,
                flex_roles=(),
                waitlisted=waitlisted,
            )
        return event, occurrence

    def make_remove_view(
        self,
        fake_bot: Any,
        event: Any,
        occurrence: Any,
        names: dict[int, str | None] | None = None,
        page: int = 0,
    ) -> RemoveSignupsView:
        draft = draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )
        signups = fake_bot.event_store.get_signups(occurrence.occurrence_id)
        if names is None:
            names = {
                signup.discord_user_id: f"User {signup.discord_user_id}"
                for signup in signups
            }
        return RemoveSignupsView(
            fake_bot,
            draft,
            occurrence,
            signups,
            names,
            page,
        )

    def make_remove_interaction(self) -> Any:
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()
        return interaction

    def test_edit_preview_offers_the_remove_button(
        self,
        fake_bot: Any,
    ) -> None:
        draft = draft_from_event(
            make_edit_event(EventStore(":memory:")),
            ZoneInfo("UTC"),
        )
        view = EventEditConfirmView(fake_bot, draft)

        labels = [
            item.label
            for item in view.children
            if isinstance(item, discord.ui.Button)
        ]
        assert "Remove sign-ups" in labels

    async def test_button_reports_an_empty_roster(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )

        await view.remove_signups.callback(interaction)

        interaction.response.edit_message.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        assert (
            "Nobody is signed up"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_button_requires_the_create_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = self.make_full_roster(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(message=ephemeral_message())

        await view.remove_signups.callback(interaction)

        interaction.response.edit_message.assert_not_awaited()
        assert (
            "required role"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_button_opens_the_member_picker(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = self.make_full_roster(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        interaction = self.make_remove_interaction()

        await view.remove_signups.callback(interaction)

        kwargs = interaction.edit_original_response.await_args.kwargs
        picker = kwargs["view"]
        assert isinstance(picker, RemoveSignupsView)
        select = next(
            item
            for item in picker.children
            if isinstance(item, RemoveSignupsSelect)
        )
        # Only the roster, never the rest of the guild, and one pick per
        # member on it.
        assert [option.value for option in select.options] == [
            "1",
            "2",
            "3",
            "4",
            "5",
            "6",
        ]
        assert select.min_values == 1
        assert select.max_values == 6
        # Names are resolved through Discord because the bot has no member
        # cache, and the seating each member holds rides along as the
        # description.
        assert [option.label for option in select.options] == [
            f"User {user_id}" for user_id in (1, 2, 3, 4, 5, 6)
        ]
        assert select.options[0].description == "Signed up as Quickness Heal"
        assert select.options[5].description == "Waitlisted"
        # The roster embed stays on screen: it shows the seating that the
        # picker's one-line descriptions cannot.
        embeds = kwargs["embeds"]
        assert len(embeds) == 1
        rendered = "\n".join(
            field.value for field in embeds[0].fields if field.value
        )
        for user_id in (1, 2, 3, 4, 5, 6):
            assert f"<@{user_id}>" in rendered

    async def test_picker_drops_members_who_left_the_server(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The picker's name lookups double as the membership check, so anyone
        # who left is off the roster before it is drawn - a leader is never
        # offered a seat holder who cannot even see the event.
        event, occurrence = self.make_full_roster(store)
        guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 6)}
        )
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
            guild=guild,
        )
        interaction.edit_original_response = AsyncMock()

        await view.remove_signups.callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 5) is None
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        select = next(
            item
            for item in kwargs["view"].children
            if isinstance(item, RemoveSignupsSelect)
        )
        assert [option.value for option in select.options] == [
            "1",
            "2",
            "3",
            "4",
            "6",
        ]
        assert "left the server" in kwargs["content"]
        # The seat user 5 vacated goes to the waitlisted member behind them.
        promoted = store.get_signup(occurrence.occurrence_id, 6)
        assert promoted is not None
        assert not promoted.waitlisted

    async def test_picker_reports_an_entirely_departed_roster(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
            guild=FakeGuild({}),
        )
        interaction.edit_original_response = AsyncMock()

        await view.remove_signups.callback(interaction)

        assert store.get_signups(occurrence.occurrence_id) == []
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        # Nothing left to pick from, so the picker is not drawn at all.
        assert kwargs["view"] is None
        assert "left the server" in kwargs["content"]

    async def test_picker_only_lists_members_who_are_signed_up(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The whole point of the roster-derived picker: a member of the guild
        # who never signed up must not be selectable.
        event, _ = self.make_full_roster(store)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        interaction = self.make_remove_interaction()

        await view.remove_signups.callback(interaction)

        picker = interaction.edit_original_response.await_args.kwargs["view"]
        assert "99" not in select_option_values(picker)

    async def test_picker_falls_back_to_the_id_when_a_name_is_unavailable(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A failed lookup must not drop the option: an unnamed member is still
        # removable, a missing one is not.
        event, occurrence = self.make_full_roster(store)
        fake_bot.fetch_user_errors[3] = not_found_error()
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        interaction = self.make_remove_interaction()

        await view.remove_signups.callback(interaction)

        picker = interaction.edit_original_response.await_args.kwargs["view"]
        select = next(
            item
            for item in picker.children
            if isinstance(item, RemoveSignupsSelect)
        )
        labels = {option.value: option.label for option in select.options}
        assert labels["3"] == "Member 3"
        assert labels["2"] == "User 2"

    def test_picker_pages_a_roster_past_the_select_cap(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A WvW roster seats 50, but a select holds at most 25 options.
        event, occurrence = make_posted_edit_event(store)
        for user_id in range(1, 31):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=False,
            )
        view = self.make_remove_view(fake_bot, event, occurrence)

        assert view.page_count == 2
        assert len(select_option_values(view)) == 25
        assert select_option_values(view) == [
            str(user_id) for user_id in range(1, 26)
        ]
        assert nav_button(view, "Previous").disabled
        assert not nav_button(view, "Next").disabled
        assert "page 1 of 2" in view.prompt()

    def test_picker_hides_navigation_for_a_single_page(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)

        labels = [
            item.label
            for item in view.children
            if isinstance(item, discord.ui.Button)
        ]
        assert labels == ["Back"]
        assert "page 1 of" not in view.prompt()

    async def test_next_page_renders_the_rest_of_the_roster(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
        for user_id in range(1, 31):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=False,
            )
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await nav_button(view, "Next").callback(interaction)

        kwargs = interaction.response.edit_message.await_args.kwargs
        following = kwargs["view"]
        assert isinstance(following, RemoveSignupsView)
        assert following.page == 1
        assert select_option_values(following) == [
            str(user_id) for user_id in range(26, 31)
        ]
        assert not nav_button(following, "Previous").disabled
        assert nav_button(following, "Next").disabled
        assert "page 2 of 2" in kwargs["content"]

    async def test_removal_frees_the_slot_and_promotes_the_waitlist(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        assert store.get_signup(occurrence.occurrence_id, 2) is None
        promoted = store.get_signup(occurrence.occurrence_id, 6)
        assert promoted is not None
        assert not promoted.waitlisted
        assert promoted.assigned_role is EventRole.DPS
        # The removed member is dropped from the event thread and the public
        # message is re-rendered against the new roster.
        channel.thread.remove_user.assert_awaited_once()
        channel.partial_message.edit.assert_awaited()
        # The preview comes back with the updated roster and the edit controls.
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "Removed <@2>" in kwargs["content"]
        assert "<@6> moved up from the waitlist." in kwargs["content"]
        assert isinstance(kwargs["view"], EventEditConfirmView)
        assert len(kwargs["embeds"]) == 2

    async def test_removal_frees_the_seat_to_someone_still_here(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        # The picker was drawn from a check that found everyone present.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in range(1, 8)}
        )
        await check_roster_membership(
            fake_bot, event, occurrence, force=True
        )
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=7,
            role=EventRole.DPS,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )
        view = self.make_remove_view(fake_bot, event, occurrence)
        # 6 - first in the queue - leaves while the picker sits open.
        fake_bot.guild = FakeGuild(
            {
                user_id: f"User {user_id}"
                for user_id in (1, 2, 3, 4, 5, 7)
            }
        )
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        # Answering the removal from the picker's own check would hand the
        # freed seat to a member who has left the server.
        assert store.get_signup(occurrence.occurrence_id, 6) is None
        promoted = store.get_signup(occurrence.occurrence_id, 7)
        assert promoted is not None
        assert not promoted.waitlisted

    async def test_removal_stops_when_a_removal_retires_the_run(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        # The event post is gone, so the first pick's own removal refreshes a
        # message that answers NotFound - and that retires the run, well
        # before its scheduled end.
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2, 3))

        assert store.get_signup(occurrence.occurrence_id, 2) is None
        # The clock has not passed, so only the stored status says the run is
        # over. Judging the loop on the schedule alone would report 3 as never
        # signed up while their row is still there, and rebuild the edit
        # preview over a roster that is history.
        assert store.get_signup(occurrence.occurrence_id, 3) is not None
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "<@3>" in kwargs["content"]
        assert "ended before" in kwargs["content"]
        assert "not signed up" not in kwargs["content"]
        assert kwargs["view"] is None

    async def test_a_pick_the_check_took_off_is_not_also_kept(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        # 5 has left, so the batch's check takes them off before the loop.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 6)}
        )
        real_remove = store.remove_signup

        def end_the_event_after_the_first_pick(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            signup = real_remove(occurrence_id, discord_user_id)
            if discord_user_id == 2:
                store.set_occurrence_start_time(
                    occurrence_id,
                    datetime.now(UTC)
                    - timedelta(minutes=event.duration_minutes + 1),
                )
            return signup

        store.remove_signup = (  # type: ignore[method-assign]
            end_the_event_after_the_first_pick
        )
        interaction = self.make_remove_interaction()

        # 5 is picked after 2, so an unfiltered batch would still be holding
        # them when the event ends and count them among the kept.
        await view.remove(interaction, picked_users(2, 5, 3))

        assert interaction.edit_original_response.await_args is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        # 5 went because they had left, 3 was kept because the event ended.
        # Claiming both of 5 would be the summary contradicting itself.
        assert "left the server" in content
        assert "ended before" in content
        kept = content.split("ended before")[1]
        assert "<@3>" in kept
        assert "<@5>" not in kept

    async def test_removal_credits_a_pick_the_check_took_off(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        # 5 leaves while the picker sits open, so the batch's own check is
        # what takes them off rather than the removal below.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 6)}
        )
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(5))

        assert store.get_signup(occurrence.occurrence_id, 5) is None
        assert interaction.edit_original_response.await_args is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        # The commander asked for them off and they are off; saying they were
        # never signed up would deny the removal this confirmation made.
        assert "left the server" in content
        assert "not signed up" not in content

    async def test_removal_stops_when_the_check_retires_the_run(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        # 6 has left, and the post they would be removed from is gone: the
        # refresh answers NotFound and retires the occurrence mid-check.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 5)}
        )
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        # Continuing would report every pick as "not signed up" - which is
        # what each removal answers on a retired roster - and rebuild the
        # edit preview over a run that has already been replaced.
        assert store.get_signup(occurrence.occurrence_id, 2) is not None
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "already ended" in kwargs["content"]
        assert kwargs["view"] is None

    async def test_picker_stops_when_the_check_retires_the_run(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        # 1 has left, and the post their removal refreshes is gone: the
        # NotFound behind that retires the run before the picker is drawn.
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
            guild=FakeGuild(
                {user_id: f"User {user_id}" for user_id in (2, 3, 4, 5, 6)}
            ),
        )
        interaction.edit_original_response = AsyncMock()

        await view.remove_signups.callback(interaction)

        # The picker would only be refused on submission; there is no reason
        # to offer a roster that is already history.
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "already ended" in kwargs["content"]
        assert kwargs["view"] is None

    async def test_removal_judges_the_end_by_a_duration_saved_mid_check(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A run that is under way, so a shorter duration can put its end
        # behind us while the lookups are in flight.
        event, occurrence = make_ongoing_edit_event(store)
        for user_id, role, waitlisted in (
            (1, EventRole.QUICKNESS_HEAL, False),
            (2, EventRole.DPS, False),
            (3, EventRole.DPS, False),
            (4, EventRole.ALACRITY_DPS, False),
            (5, EventRole.DPS, False),
            (6, EventRole.DPS, True),
        ):
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=role,
                assigned_role=None if waitlisted else role,
                flex_roles=(),
                waitlisted=waitlisted,
            )
        guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 5, 6)}
        )
        real_fetch = guild.fetch_member

        async def shorten_the_event(user_id: int) -> Any:
            # Another leader saves a one-minute duration while the batch's
            # lookups are in flight, which puts this run behind us.
            store.update_event(
                event_id=event.event_id,
                category=event.category,
                title=event.title,
                description=event.description,
                channel_id=event.channel_id,
                leader_discord_id=event.leader_discord_id,
                start_time=event.start_time,
                duration_minutes=1,
                repeat_frequency=event.repeat_frequency,
                repeat_days=event.repeat_days,
            )
            return await real_fetch(user_id)

        guild.fetch_member = shorten_the_event  # type: ignore[method-assign]
        fake_bot.guild = guild
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        # Judged by the duration the event carries now, the run is over, so
        # nobody comes off a roster that is history.
        assert store.get_signup(occurrence.occurrence_id, 2) is not None
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "already ended" in kwargs["content"]

    async def test_removal_offers_no_preview_when_the_last_one_retires_it(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 5, 6)}
        )
        # The post was deleted by hand, so the one removal in this batch
        # refreshes a message that is gone and retires the run - with no
        # iteration behind it to notice.
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        retired = store.get_occurrence(occurrence.occurrence_id)
        assert retired is not None
        assert retired.status is EventStatus.OVER
        # The removal itself stands; what must not follow it is an edit
        # preview over a run that has been replaced.
        assert store.get_signup(occurrence.occurrence_id, 2) is None
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert kwargs["embeds"] == []

    async def test_removal_answers_when_the_run_reread_is_refused(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        # 5 has left, so the check frees the DPS seat 6 is waiting for.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 6)}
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
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()
        channel.thread.send.reset_mock()

        await view.remove(interaction, picked_users(2))

        # The message already said the removals were under way, so an error
        # escaping here would leave the commander on it - and lose the
        # promotion the check committed.
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "could not be read" in kwargs["content"]
        assert channel.thread.send.await_count == 1
        assert channel.thread.send.await_args is not None
        assert "<@6>" in channel.thread.send.await_args.args[0]

    async def test_picker_answers_when_the_roster_read_is_refused(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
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
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        # 1 has left; reads start failing once their removal is committed.
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
            guild=FakeGuild(
                {user_id: f"User {user_id}" for user_id in (2, 3, 4, 5, 6)}
            ),
        )
        interaction.edit_original_response = AsyncMock()

        await view.remove_signups.callback(interaction)

        # The response already said the roster was loading, so an error
        # escaping here would leave the commander on it for good.
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "could not be read" in kwargs["content"]
        assert kwargs["view"] is None

    async def test_removal_keeps_what_it_did_when_a_read_is_refused(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 5, 6)}
        )
        real_get_occurrence = store.get_occurrence
        real_remove = store.remove_signup
        refusing = False

        def arm_the_refusal(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            # Reads start failing once the first pick is off the roster.
            nonlocal refusing
            result = real_remove(occurrence_id, discord_user_id)
            refusing = True
            return result

        def refuse_once_armed(occurrence_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_occurrence(occurrence_id)

        store.remove_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_once_armed
        )
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2, 3))

        # The first removal stands; the second is reported as kept rather
        # than the response sitting on "Removing…" for good, and the wording
        # says the store would not answer rather than that the event ended.
        assert store.get_signup(occurrence.occurrence_id, 2) is None
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "could not be read" in kwargs["content"]
        assert "<@3>" in kwargs["content"]
        assert kwargs["view"] is None

    async def test_removal_does_not_call_a_refused_read_an_absence(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 5, 6)}
        )
        real_get_event = store.get_event
        calls = {"count": 0}

        def refuse_the_removals_read(event_id: int) -> Any:
            # The batch's own reads keep working; only the one inside
            # remove_signup fails.
            calls["count"] += 1
            if calls["count"] == 4:
                raise SQLAlchemyError("boom")
            return real_get_event(event_id)

        store.get_event = (  # type: ignore[method-assign]
            refuse_the_removals_read
        )
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        # Their signup is still on the roster, so "was not signed up" would
        # be the wrong thing to tell the commander about it.
        assert store.get_signup(occurrence.occurrence_id, 2) is not None
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "could not be read" in kwargs["content"]
        assert "<@2>" in kwargs["content"]
        assert "not signed up" not in kwargs["content"]

    async def test_picker_is_built_from_what_a_partial_prune_left(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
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
        draft = draft_from_event(event, ZoneInfo("UTC"))
        view = EventEditConfirmView(fake_bot, draft)
        # 1 and 5 have left. The first removal commits, the second refuses,
        # and the check reports nothing because it could not finish.
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
            guild=FakeGuild(
                {user_id: f"User {user_id}" for user_id in (2, 3, 4, 6)}
            ),
        )
        interaction.edit_original_response = AsyncMock()

        await view.remove_signups.callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 1) is None
        assert interaction.edit_original_response.await_args is not None
        picker = interaction.edit_original_response.await_args.kwargs["view"]
        # Offering a seat that is already vacant would remove nobody and
        # report the pick as never having been signed up.
        assert "1" not in select_option_values(picker)

    async def test_removal_takes_several_members_at_once(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2, 3))

        assert store.get_signup(occurrence.occurrence_id, 2) is None
        assert store.get_signup(occurrence.occurrence_id, 3) is None
        # Only one waitlisted member existed, so only one seat is refilled.
        remaining = store.get_signups(occurrence.occurrence_id)
        assert {signup.discord_user_id for signup in remaining} == {1, 4, 5, 6}
        assert not any(signup.waitlisted for signup in remaining)
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Removed <@2>, <@3>" in content

    async def test_promoting_then_removing_the_same_member_is_not_reported(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Picking a seated member (2) together with the waitlisted member (6):
        # removing 2 promotes 6, and 6 is then removed by the next iteration.
        # 6 ends up off the roster, so the summary must not also claim they
        # moved up from the waitlist.
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2, 6))

        assert store.get_signup(occurrence.occurrence_id, 2) is None
        assert store.get_signup(occurrence.occurrence_id, 6) is None
        remaining = store.get_signups(occurrence.occurrence_id)
        assert {signup.discord_user_id for signup in remaining} == {1, 3, 4, 5}
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Removed <@2>, <@6>" in content
        assert "moved up from the waitlist" not in content

    async def test_multiple_removals_send_one_merged_thread_ping(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2, 3))

        # Each removal resettles the roster separately, but the leader made
        # one edit, so the thread hears one merged announcement.
        channel.thread.send.assert_awaited_once()
        send = channel.thread.send.await_args
        assert send is not None
        content = send.args[0]
        assert "<@6>" in content
        assert "moved up from the waitlist" in content

    async def test_promoted_then_removed_member_is_not_pinged(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2, 6))

        # 6 was promoted by 2's removal and then removed themselves; nothing
        # about the net result is worth announcing.
        channel.thread.send.assert_not_awaited()

    async def test_removal_reports_members_who_were_not_signed_up(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2, 99))

        assert store.get_signup(occurrence.occurrence_id, 2) is None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Removed <@2>" in content
        assert "<@99> was not signed up" in content

    async def test_removal_requires_the_create_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = make_interaction(message=ephemeral_message())
        interaction.edit_original_response = AsyncMock()

        await view.remove(interaction, picked_users(2))

        assert store.get_signup(occurrence.occurrence_id, 2) is not None
        interaction.edit_original_response.assert_not_awaited()
        assert (
            "required role"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_removal_after_the_event_ended_keeps_the_roster(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The picker can sit open past the end of the event; a finished roster
        # is history, and promoting off its waitlist would rewrite it.
        event, occurrence = self.make_full_roster(store)
        store.set_occurrence_start_time(
            occurrence.occurrence_id,
            datetime.now(UTC) - timedelta(hours=3),
        )
        refetched = store.get_occurrence(occurrence.occurrence_id)
        assert refetched is not None
        occurrence = refetched
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        assert store.get_signup(occurrence.occurrence_id, 2) is not None
        waitlisted = store.get_signup(occurrence.occurrence_id, 6)
        assert waitlisted is not None
        assert waitlisted.waitlisted
        interaction.edit_original_response.assert_not_awaited()
        assert (
            "already ended"
            in interaction.response.edit_message.await_args.kwargs["content"]
        )

    async def test_removal_stops_when_the_event_ends_mid_loop(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The end check runs once before the loop, but remove_signup awaits
        # Discord I/O between members, so the event can cross its end partway
        # through. Every member still pending when it does must be left alone.
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()
        real_remove = store.remove_signup

        def end_the_event_after_the_first(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            signup = real_remove(occurrence_id, discord_user_id)
            store.set_occurrence_start_time(
                occurrence_id,
                datetime.now(UTC)
                - timedelta(minutes=event.duration_minutes + 1),
            )
            return signup

        store.remove_signup = (  # type: ignore[method-assign]
            end_the_event_after_the_first
        )

        await view.remove(interaction, picked_users(2, 3, 4))

        # Only the first pick, applied while the event was still live, is gone;
        # the members pending when it ended stay signed up.
        assert store.get_signup(occurrence.occurrence_id, 2) is None
        assert store.get_signup(occurrence.occurrence_id, 3) is not None
        assert store.get_signup(occurrence.occurrence_id, 4) is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        # The edit session is void once the event ends, so no preview returns.
        assert kwargs["view"] is None
        assert "Removed <@2>" in kwargs["content"]
        assert "ended before" in kwargs["content"]
        assert "<@3>" in kwargs["content"]
        assert "<@4>" in kwargs["content"]

    async def test_removal_reads_the_event_back_between_members(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The run's end is the event's duration, not the occurrence's, so a
        # leader shortening it mid-batch is only visible to a re-read of the
        # event itself.
        event, occurrence = self.make_full_roster(store)
        store.set_occurrence_start_time(
            occurrence.occurrence_id,
            datetime.now(UTC) - timedelta(minutes=30),
        )
        running = store.get_occurrence(occurrence.occurrence_id)
        assert running is not None
        view = self.make_remove_view(fake_bot, event, running)
        interaction = self.make_remove_interaction()
        real_remove = store.remove_signup

        def shorten_the_event_after_the_first(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            signup = real_remove(occurrence_id, discord_user_id)
            saved = store.get_event(event.event_id)
            assert saved is not None
            store.update_event(
                event_id=saved.event_id,
                category=saved.category,
                title=saved.title,
                description=saved.description,
                channel_id=saved.channel_id,
                leader_discord_id=saved.leader_discord_id,
                start_time=saved.start_time,
                duration_minutes=5,
                repeat_frequency=saved.repeat_frequency,
                repeat_days=saved.repeat_days,
            )
            return signup

        store.remove_signup = (  # type: ignore[method-assign]
            shorten_the_event_after_the_first
        )

        await view.remove(interaction, picked_users(2, 3, 4))

        # The members pending when the run ended are kept, and told so:
        # judging the end by the duration this batch opened with would have
        # each removal refused a level down and reported as somebody who was
        # never signed up.
        assert store.get_signup(running.occurrence_id, 2) is None
        assert store.get_signup(running.occurrence_id, 3) is not None
        assert store.get_signup(running.occurrence_id, 4) is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert "ended before" in kwargs["content"]
        assert "not signed up" not in kwargs["content"]

    async def test_removal_reports_a_deleted_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        store.delete_event(event.event_id)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        interaction.edit_original_response.assert_not_awaited()
        assert (
            "no longer exists"
            in interaction.response.edit_message.await_args.kwargs["content"]
        )

    async def test_back_returns_to_the_edit_preview(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await nav_button(view, "Back").callback(interaction)

        assert store.get_signup(occurrence.occurrence_id, 2) is not None
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventEditConfirmView)

    async def test_removed_members_are_told_by_direct_message(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The thread announcement never reaches them: the removal already took
        # them out of the event thread.
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        fake_bot.users[2].send.assert_awaited_once()
        content = fake_bot.users[2].send.await_args.args[0]
        assert "Original Title" in content
        assert f"<t:{int(occurrence.start_time.timestamp())}:F>" in content

    async def test_members_who_were_not_signed_up_are_not_messaged(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(99))

        assert 99 not in fake_bot.users

    async def test_removal_disables_auto_signup_and_says_so(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Without this the member is seated again as soon as the next
        # occurrence of the series is seeded.
        event, occurrence = self.make_repeating_roster(store)
        store.set_auto_signup(
            event.event_id,
            2,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        stored = store.get_auto_signup(event.event_id, 2)
        assert stored is not None
        assert stored.choice is AutoSignupChoice.NO
        content = fake_bot.users[2].send.await_args.args[0]
        assert "Automatic sign-up for this event has been turned off" in content

    async def test_removal_leaves_a_declined_auto_signup_alone(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # NEVER_ASK already means automatic sign-up is off; overwriting it with
        # NO would quietly re-enable the prompt the member switched off.
        event, occurrence = self.make_repeating_roster(store)
        store.set_auto_signup(
            event.event_id,
            2,
            AutoSignupChoice.NEVER_ASK,
            None,
            (),
        )
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        stored = store.get_auto_signup(event.event_id, 2)
        assert stored is not None
        assert stored.choice is AutoSignupChoice.NEVER_ASK
        content = fake_bot.users[2].send.await_args.args[0]
        assert "Automatic sign-up" not in content

    async def test_removal_dm_omits_auto_signup_for_a_one_off_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_full_roster(store)
        store.set_auto_signup(
            event.event_id,
            2,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        content = fake_bot.users[2].send.await_args.args[0]
        assert "Automatic sign-up" not in content

    async def test_a_closed_dm_is_reported_and_the_rest_still_go_out(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A member can block the bot or close their DMs. That must not abort
        # the removal or the notices behind it.
        event, occurrence = self.make_full_roster(store)
        fake_bot.dm_errors[2] = forbidden_error(50007)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2, 3))

        assert store.get_signup(occurrence.occurrence_id, 2) is None
        assert store.get_signup(occurrence.occurrence_id, 3) is None
        fake_bot.users[3].send.assert_awaited_once()
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Removed <@2>, <@3>" in content
        assert "Could not send a direct message to <@2>" in content

    async def test_an_occurrence_seeded_during_the_removal_is_reconciled(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # remove_signup refreshes the public message, and a refresh that finds
        # the message gone (or that crosses the occurrence's end) seeds the
        # next occurrence from the preference that is still enabled at that
        # point. The DM promises the member will not be signed up again, so
        # that seat has to go with the preference.
        event, occurrence = self.make_repeating_roster(store)
        for user_id in (2, 5):
            store.set_auto_signup(
                event.event_id,
                user_id,
                AutoSignupChoice.YES,
                EventRole.DPS,
                (),
            )
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        seeded = [
            following
            for following in store.get_event_occurrences(event.event_id)
            if following.start_time > occurrence.start_time
        ]
        assert len(seeded) == 1
        # User 5 keeps their automatic seat, which is what proves the seeding
        # (and its auto sign-ups) really ran during the removal.
        assert store.get_signup(seeded[0].occurrence_id, 5) is not None
        assert store.get_signup(seeded[0].occurrence_id, 2) is None
        content = fake_bot.users[2].send.await_args.args[0]
        assert "Automatic sign-up for this event has been turned off" in content

    async def test_a_seat_on_a_posted_next_occurrence_is_named_in_the_dm(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # A posted roster may hold a deliberate signup, so the seat stands -
        # but the DM must not claim the member is off every future roster.
        event, occurrence = self.make_repeating_roster(store)
        store.set_auto_signup(
            event.event_id,
            2,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        following = store.create_occurrence(
            event.event_id,
            occurrence.start_time + timedelta(days=1),
        )
        store.set_occurrence_message(following.occurrence_id, 1234, 556, 778)
        store.add_signup(
            occurrence_id=following.occurrence_id,
            discord_user_id=2,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        assert store.get_signup(following.occurrence_id, 2) is not None
        content = fake_bot.users[2].send.await_args.args[0]
        assert "still signed up for the next occurrence" in content
        assert f"<t:{int(following.start_time.timestamp())}:F>" in content

    async def test_a_closed_dm_still_disables_auto_signup(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_repeating_roster(store)
        store.set_auto_signup(
            event.event_id,
            2,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        fake_bot.dm_errors[2] = forbidden_error(50007)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        await view.remove(interaction, picked_users(2))

        stored = store.get_auto_signup(event.event_id, 2)
        assert stored is not None
        assert stored.choice is AutoSignupChoice.NO

    async def test_removal_logging_keeps_the_event_out_of_the_log(
        self,
        fake_bot: Any,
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
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        self.seat_roster(store, occurrence)
        store.set_auto_signup(
            event.event_id,
            2,
            AutoSignupChoice.YES,
            EventRole.DPS,
            (),
        )
        fake_bot.dm_errors[3] = forbidden_error(50007)
        view = self.make_remove_view(fake_bot, event, occurrence)
        interaction = self.make_remove_interaction()

        with caplog.at_level("DEBUG"):
            await view.remove(interaction, picked_users(2, 3))

        # The direct message carries the event title, so neither the event nor
        # the message body may reach the log.
        assert title not in caplog.text
        assert description not in caplog.text
        assert "turned off" not in caplog.text
        # The workflow still has to be traceable end to end.
        assert "Disabled auto signup on removal" in caplog.text
        assert "Sending direct message" in caplog.text
        assert "Delivered direct message" in caplog.text
        assert "Could not deliver a direct message" in caplog.text
        assert "Applied roster removal" in caplog.text


def add_select(view: AddSignupsView) -> AddSignupsSelect:
    return next(
        item for item in view.children if isinstance(item, AddSignupsSelect)
    )


def add_back_button(view: AddSignupsView) -> Any:
    return next(
        item
        for item in view.children
        if isinstance(item, discord.ui.Button) and item.label == "Back"
    )


class TestAddSignups:
    """Manually putting members on an event's roster from /event edit."""

    def make_event(
        self,
        store: EventStore,
        category: EventCategory = EventCategory.FRACTAL,
        *,
        posted: bool = True,
    ) -> Any:
        event = store.create_event(
            category=category,
            title="Original Title",
            description="Original description.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        if posted:
            store.set_occurrence_message(
                occurrence.occurrence_id,
                1234,
                555,
                777,
            )
            refetched = store.get_occurrence(occurrence.occurrence_id)
            assert refetched is not None
            occurrence = refetched
        return event, occurrence

    def make_draft(self, event: Any, occurrence: Any) -> EventDraft:
        return draft_from_event(
            event,
            ZoneInfo("UTC"),
            start_time_override=occurrence.start_time,
        )

    def make_add_view(
        self,
        fake_bot: Any,
        event: Any,
        occurrence: Any,
    ) -> AddSignupsView:
        return AddSignupsView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
        )

    def make_add_interaction(
        self,
        guild_id: int | None = 9876,
        guild: Any = None,
    ) -> Any:
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
            guild=guild,
        )
        interaction.guild_id = guild_id
        interaction.edit_original_response = AsyncMock()
        return interaction

    def change_event(
        self,
        store: EventStore,
        event: Any,
        **changes: Any,
    ) -> Any:
        # update_event replaces every field, so the unchanged ones are carried
        # over from the stored event.
        fields = {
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
        return store.update_event(
            event_id=event.event_id,
            **{**fields, **changes},
        )

    def seat(
        self,
        store: EventStore,
        occurrence: Any,
        discord_user_id: int,
        role: EventRole | None = EventRole.DPS,
        flex_roles: tuple[EventRole, ...] = (),
        waitlisted: bool = False,
    ) -> None:
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=discord_user_id,
            role=role,
            assigned_role=None if waitlisted else role,
            flex_roles=flex_roles,
            waitlisted=waitlisted,
        )

    def test_edit_preview_offers_the_add_button(
        self,
        fake_bot: Any,
    ) -> None:
        draft = draft_from_event(
            make_edit_event(EventStore(":memory:")),
            ZoneInfo("UTC"),
        )

        labels = [
            item.label
            for item in EventEditConfirmView(fake_bot, draft).children
            if isinstance(item, discord.ui.Button)
        ]
        assert "Add sign-ups" in labels

    def test_roster_editor_offers_the_add_button(
        self,
        fake_bot: Any,
    ) -> None:
        draft = replace(
            draft_from_event(
                make_edit_event(EventStore(":memory:")),
                ZoneInfo("UTC"),
            ),
            roster_only=True,
        )

        labels = [
            item.label
            for item in EventRosterEditView(fake_bot, draft).children
            if isinstance(item, discord.ui.Button)
        ]
        assert "Add sign-ups" in labels

    async def test_button_opens_the_member_search(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 1)
        view = EventEditConfirmView(
            fake_bot,
            self.make_draft(event, occurrence),
        )
        interaction = self.make_add_interaction()

        await cast(Any, view.add_signups.callback)(interaction)

        kwargs = interaction.response.edit_message.await_args.kwargs
        picker = kwargs["view"]
        assert isinstance(picker, AddSignupsView)
        # Discord's own user select: the commander searches the whole server
        # rather than a list the bot builds, so there are no options to page.
        select = add_select(picker)
        assert select.max_values == ADD_SELECT_MAX_MEMBERS
        assert select.min_values == 1
        # The current roster stays on screen above the picker.
        assert len(kwargs["embeds"]) == 1

    async def test_button_requires_the_create_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        view = EventEditConfirmView(
            fake_bot,
            self.make_draft(event, occurrence),
        )
        interaction = make_interaction(message=ephemeral_message())

        await cast(Any, view.add_signups.callback)(interaction)

        interaction.response.edit_message.assert_not_awaited()
        assert (
            "required role"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_button_refuses_an_ended_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        store.set_occurrence_start_time(
            occurrence.occurrence_id,
            datetime.now(UTC) - timedelta(hours=3),
        )
        view = EventEditConfirmView(
            fake_bot,
            self.make_draft(event, occurrence),
        )
        interaction = self.make_add_interaction()

        await cast(Any, view.add_signups.callback)(interaction)

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "already ended" in kwargs["content"]
        assert kwargs["view"] is None

    async def test_a_role_event_asks_which_role_to_seat_them_as(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        # Nothing is written until the role is answered.
        assert store.get_signups(occurrence.occurrence_id) == []
        kwargs = interaction.response.edit_message.await_args.kwargs
        role_view = kwargs["view"]
        assert isinstance(role_view, AddSignupsRoleView)
        assert "<@11>, <@12>" in kwargs["content"]
        select = next(
            item
            for item in role_view.children
            if isinstance(item, AddSignupsRoleSelect)
        )
        assert [option.value for option in select.options] == [
            role.value for role in EventRole if role is not EventRole.SUPPORT
        ]

    async def test_a_headcount_event_adds_without_asking_for_a_role(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        seated = store.get_signups(occurrence.occurrence_id)
        assert {signup.discord_user_id for signup in seated} == {11, 12}
        assert not any(signup.waitlisted for signup in seated)
        assert all(signup.role is None for signup in seated)
        # They join the event thread and the public message is re-rendered.
        assert channel.thread.add_user.await_count == 2
        channel.partial_message.edit.assert_awaited()
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "Added <@11>, <@12> to the roster." in kwargs["content"]
        assert isinstance(kwargs["view"], EventEditConfirmView)
        assert len(kwargs["embeds"]) == 2

    async def test_the_picked_role_seats_every_member(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            [],
            [11, 12],
        )
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.DPS)

        seated = store.get_signups(occurrence.occurrence_id)
        assert {signup.discord_user_id for signup in seated} == {11, 12}
        for signup in seated:
            assert signup.role is EventRole.DPS
            assert signup.assigned_role is EventRole.DPS
            # A commander cannot answer the flex question for someone else, so
            # a manual add carries the picked role alone.
            assert signup.flex_roles == ()
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Added <@11>, <@12> to the roster." in content

    async def test_added_members_are_told_who_added_them(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11])

        fake_bot.users[11].send.assert_awaited_once()
        content = fake_bot.users[11].send.await_args.args[0]
        assert content == (
            "<@42> added you to [Original Title]"
            "(https://discord.com/channels/9876/1234/555)."
        )

    async def test_the_link_points_at_the_channel_the_event_was_posted_to(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # An event whose channel was changed keeps occurrences that were not
        # re-posted where they already live, so the link follows the message.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        self.change_event(store, event, channel_id=4321)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11])

        content = fake_bot.users[11].send.await_args.args[0]
        assert "/9876/1234/555)" in content

    async def test_an_unposted_occurrence_names_the_event_without_a_link(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(
            store,
            EventCategory.WVW,
            posted=False,
        )
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11])

        content = fake_bot.users[11].send.await_args.args[0]
        assert content == "<@42> added you to **Original Title**."

    async def test_a_bracket_in_the_title_cannot_break_the_link(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        self.change_event(store, event, title="CM [exp] run")
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11])

        content = fake_bot.users[11].send.await_args.args[0]
        assert content == (
            "<@42> added you to [CM \\[exp\\] run]"
            "(https://discord.com/channels/9876/1234/555)."
        )

    async def test_a_closed_dm_is_reported_but_keeps_the_signup(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        fake_bot.dm_errors[11] = forbidden_error(50007)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        assert store.get_signup(occurrence.occurrence_id, 11) is not None
        assert store.get_signup(occurrence.occurrence_id, 12) is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Could not send a direct message to <@11>" in content

    async def test_a_member_who_is_already_signed_up_is_left_alone(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Re-adding them would rewrite their signup row, and with it the
        # sign-up time their seating priority is read from.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        self.seat(store, occurrence, 11, role=None)
        original = store.get_signup(occurrence.occurrence_id, 11)
        assert original is not None
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        unchanged = store.get_signup(occurrence.occurrence_id, 11)
        assert unchanged is not None
        assert unchanged.signed_up_at == original.signed_up_at
        fake_bot.users[11].send.assert_not_awaited()
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Added <@12> to the roster." in content
        assert "<@11> was already signed up for this event." in content

    async def test_a_full_roster_puts_the_addition_on_the_waitlist(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 1, EventRole.QUICKNESS_HEAL)
        for user_id in (2, 3, 4, 5):
            self.seat(store, occurrence, user_id, EventRole.DPS)
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11],
        )
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.DPS)

        added = store.get_signup(occurrence.occurrence_id, 11)
        assert added is not None
        assert added.waitlisted
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert (
            "No open seat could take <@11>, so they were added to the "
            "waitlist." in content
        )
        assert "Added <@11> to the roster." not in content
        # They are still told, because they are on the event either way.
        fake_bot.users[11].send.assert_awaited_once()

    async def test_an_addition_seats_against_a_freshly_checked_roster(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 1, EventRole.QUICKNESS_HEAL)
        self.seat(store, occurrence, 2, EventRole.ALACRITY_DPS)
        for user_id in (3, 4, 5):
            self.seat(store, occurrence, user_id, EventRole.DPS)
        # /event edit checked this roster before drawing the picker, and
        # found everyone present.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 5, 11)}
        )
        await check_roster_membership(
            fake_bot, event, occurrence, force=True
        )
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11],
        )
        # 5 leaves while the picker and its role step sit open.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 11)}
        )
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.DPS)

        # Seating against the preview's answer would spend the batch's one
        # free seat on somebody who is no longer in the server.
        assert store.get_signup(occurrence.occurrence_id, 5) is None
        added = store.get_signup(occurrence.occurrence_id, 11)
        assert added is not None
        assert not added.waitlisted

    async def test_an_addition_answers_when_the_run_reread_is_refused(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        private_payload = "private-roster-read-error"
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 1, EventRole.QUICKNESS_HEAL)
        for user_id in (2, 3, 4, 5):
            self.seat(store, occurrence, user_id, EventRole.DPS)
        # 5 has left, so the batch's own check takes them off - and the store
        # starts refusing reads the moment that removal is committed.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 2, 3, 4, 11)}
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
                raise SQLAlchemyError(private_payload)
            return real_get_occurrence(occurrence_id)

        store.set_auto_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_once_armed
        )
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11],
        )
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.DPS)

        # The response already said the members were being added, so an error
        # escaping here would leave the commander on it.
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "could not be read" in kwargs["content"]
        assert "<@11>" in kwargs["content"]

        assert "during a roster addition" in caplog.text
        assert private_payload not in caplog.text
        assert private_payload not in kwargs["content"]

    async def test_an_addition_reports_what_it_did_when_a_read_fails(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 1, EventRole.QUICKNESS_HEAL)
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 11)}
        )
        real_get_occurrence = store.get_occurrence
        real_add_signup = store.add_signup
        refusing = False

        def arm_the_refusal(*args: Any, **kwargs: Any) -> Any:
            # Seating the picked member is the last thing the loop does, so
            # this pins the failure to the reads that come after it.
            nonlocal refusing
            result = real_add_signup(*args, **kwargs)
            refusing = True
            return result

        def refuse_once_armed(occurrence_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_occurrence(occurrence_id)

        store.add_signup = arm_the_refusal  # type: ignore[method-assign]
        store.get_occurrence = (  # type: ignore[method-assign]
            refuse_once_armed
        )
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11],
        )
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.DPS)

        # The seat is committed, so the summary has to go out rather than the
        # error taking it, the notices and the announcement with it.
        assert real_get_occurrence(occurrence.occurrence_id) is not None
        assert store.get_signup(occurrence.occurrence_id, 11) is not None
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "<@11>" in kwargs["content"]
        assert "could not be read" in kwargs["content"]

    async def test_an_addition_answers_when_the_seat_read_is_refused(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 1, EventRole.QUICKNESS_HEAL)
        guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (1, 11)}
        )
        real_fetch = guild.fetch_member
        real_get_signup = store.get_signup
        refusing = False

        async def arm_the_refusal(user_id: int) -> Any:
            # By the time the check's lookups run, the next seat read is the
            # one the loop takes to see whether this member is already on.
            nonlocal refusing
            refusing = True
            return await real_fetch(user_id)

        def refuse_once_armed(occurrence_id: int, discord_user_id: int) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_signup(occurrence_id, discord_user_id)

        guild.fetch_member = arm_the_refusal  # type: ignore[method-assign]
        fake_bot.guild = guild
        store.get_signup = refuse_once_armed  # type: ignore[method-assign]
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11],
        )
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.DPS)

        # The response already says the members are being added, so this has
        # to answer rather than escape.
        assert interaction.edit_original_response.await_args is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "could not be read" in kwargs["content"]
        assert "<@11>" in kwargs["content"]

    async def test_an_addition_reports_the_notices_a_refused_read_lost(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        real_get_signup = store.get_signup
        refusing = False
        recipient = await fake_bot.fetch_user(11)

        async def arm_the_refusal(*args: Any, **kwargs: Any) -> None:
            # The first notice has gone out, so the read that refuses is the
            # one the loop takes to see the second member is still seated.
            nonlocal refusing
            refusing = True

        recipient.send = AsyncMock(side_effect=arm_the_refusal)

        def refuse_once_armed(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            nonlocal refusing
            if refusing:
                refusing = False
                raise SQLAlchemyError("boom")
            return real_get_signup(occurrence_id, discord_user_id)

        store.get_signup = refuse_once_armed  # type: ignore[method-assign]
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        # Both seats are committed, so the refusal costs the one notice it
        # stopped rather than the summary that has to report it.
        assert real_get_signup(occurrence.occurrence_id, 11) is not None
        assert real_get_signup(occurrence.occurrence_id, 12) is not None
        fake_bot.users[12].send.assert_not_awaited()
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Added <@11>, <@12> to the roster." in content
        assert "Could not send a direct message to <@12>" in content

    async def test_an_addition_answers_when_the_waitlist_read_is_refused(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        real_get_signup = store.get_signup
        refusing = False
        recipient = await fake_bot.fetch_user(11)

        async def arm_the_refusal(*args: Any, **kwargs: Any) -> None:
            # The only notice has gone out, so the seat reads left are the
            # ones that work out who ended up on the waitlist.
            nonlocal refusing
            refusing = True

        recipient.send = AsyncMock(side_effect=arm_the_refusal)

        def refuse_once_armed(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_signup(occurrence_id, discord_user_id)

        store.get_signup = refuse_once_armed  # type: ignore[method-assign]
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        with caplog.at_level("ERROR"):
            await view.pick(interaction, [11])

        # The seat is committed and the member has been told, so a store
        # that will not say who is on the waitlist costs that line alone.
        assert real_get_signup(occurrence.occurrence_id, 11) is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Added <@11> to the roster." in content
        assert "waitlist" not in content
        assert (
            "Could not read back who a roster addition waitlisted"
            in caplog.text
        )

    async def test_a_refused_waitlist_read_keeps_what_the_seats_said(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 1, EventRole.QUICKNESS_HEAL)
        for user_id in (2, 3, 4, 5):
            self.seat(store, occurrence, user_id, EventRole.DPS)
        real_get_signup = store.get_signup
        refusing = False
        recipient = await fake_bot.fetch_user(11)

        async def arm_the_refusal(*args: Any, **kwargs: Any) -> None:
            # The notice has gone out, so the seat reads left are the ones
            # that work out who ended up on the waitlist.
            nonlocal refusing
            refusing = True

        recipient.send = AsyncMock(side_effect=arm_the_refusal)

        def refuse_once_armed(
            occurrence_id: int,
            discord_user_id: int,
        ) -> Any:
            if refusing:
                raise SQLAlchemyError("boom")
            return real_get_signup(occurrence_id, discord_user_id)

        store.get_signup = refuse_once_armed  # type: ignore[method-assign]
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11],
        )
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.DPS)

        # The seating already said this member went to the waitlist.
        # Forgetting that would tell the commander the full event seated
        # them.
        added = real_get_signup(occurrence.occurrence_id, 11)
        assert added is not None
        assert added.waitlisted
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert (
            "No open seat could take <@11>, so they were added to the "
            "waitlist." in content
        )
        assert "Added <@11> to the roster." not in content

    async def test_an_addition_links_each_notice_to_the_run_as_it_stands(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        moved = FakeChannel(4321, FakeThread(888))
        fake_bot._channels[moved.id] = moved
        fake_bot._channels[moved.thread.id] = moved.thread
        first = await fake_bot.fetch_user(11)
        real_send = first.send

        async def move_the_event(*args: Any, **kwargs: Any) -> Any:
            # Another leader moves the event to a new channel between the
            # first notice and the second.
            store.set_occurrence_message(
                occurrence.occurrence_id,
                moved.id,
                999,
                moved.thread.id,
            )
            return await real_send(*args, **kwargs)

        first.send = AsyncMock(side_effect=move_the_event)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        # The first notice was right when it went out; the second must not
        # send its member to the post the run has just left.
        sent = first.send.await_args
        assert sent is not None
        assert "/9876/1234/555)" in sent.args[0]
        second = fake_bot.users[12].send.await_args
        assert second is not None
        assert "/9876/4321/999)" in second.args[0]

    async def test_a_retired_run_outranks_a_category_change_mid_notice(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        first = await fake_bot.fetch_user(11)
        real_send = first.send

        async def retire_and_change(*args: Any, **kwargs: Any) -> Any:
            # The save that changed the category refreshed a message
            # somebody had deleted, which retires the run - both land
            # between the first notice and the second.
            store.update_event(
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
            store.set_occurrence_status(
                occurrence.occurrence_id,
                EventStatus.OVER,
            )
            return await real_send(*args, **kwargs)

        first.send = AsyncMock(side_effect=retire_and_change)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        # The category change only stops the seating; the run being over is
        # what decides whether the notices still owed carry a link, so it is
        # the reason that has to reach both the member and the commander.
        second = fake_bot.users[12].send.await_args
        assert second is not None
        assert "discord.com/channels" not in second.args[0]
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "no longer available" in content

    async def test_a_notice_follows_a_move_that_changed_the_category_too(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        moved = FakeChannel(4321, FakeThread(888))
        fake_bot._channels[moved.id] = moved
        fake_bot._channels[moved.thread.id] = moved.thread
        first = await fake_bot.fetch_user(11)
        real_send = first.send

        async def change_and_move(*args: Any, **kwargs: Any) -> Any:
            # One save, two changes: the category the batch was seating
            # against, and the channel its post lives in.
            store.update_event(
                event_id=event.event_id,
                category=EventCategory.FRACTAL,
                title=event.title,
                description=event.description,
                channel_id=moved.id,
                leader_discord_id=event.leader_discord_id,
                start_time=event.start_time,
                duration_minutes=event.duration_minutes,
                repeat_frequency=event.repeat_frequency,
                repeat_days=event.repeat_days,
            )
            store.set_occurrence_message(
                occurrence.occurrence_id,
                moved.id,
                999,
                moved.thread.id,
            )
            return await real_send(*args, **kwargs)

        first.send = AsyncMock(side_effect=change_and_move)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        # The category change stops the batch, but it does not say where the
        # post went: the second notice must not point at the message the
        # move deleted.
        second = fake_bot.users[12].send.await_args
        assert second is not None
        assert "/9876/4321/999)" in second.args[0]

    async def test_an_addition_announces_into_the_thread_a_move_left(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A fractal seats one quickness, so seating a Quickness DPS flexes
        # the quickness healer onto their alacrity flex - a move this batch
        # owes the thread.
        event, occurrence = self.make_event(store)
        self.seat(
            store,
            occurrence,
            1,
            EventRole.QUICKNESS_HEAL,
            flex_roles=(EventRole.ALACRITY_HEAL,),
        )
        moved = FakeChannel(4321, FakeThread(888))
        fake_bot._channels[moved.id] = moved
        fake_bot._channels[moved.thread.id] = moved.thread
        recipient = await fake_bot.fetch_user(11)

        async def move_the_event(*args: Any, **kwargs: Any) -> None:
            # Another leader moves the event to a new channel while the one
            # notice this batch owes is going out.
            store.set_occurrence_message(
                occurrence.occurrence_id,
                moved.id,
                999,
                moved.thread.id,
            )

        recipient.send = AsyncMock(side_effect=move_the_event)
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11],
        )
        channel.thread.send.reset_mock()
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.QUICKNESS_DPS)

        # The thread the flex belongs in is the one the run has now; the
        # one it was moved out of is gone as far as its members are
        # concerned.
        flexed = store.get_signup(occurrence.occurrence_id, 1)
        assert flexed is not None
        assert flexed.assigned_role is EventRole.ALACRITY_HEAL
        moved.thread.send.assert_awaited_once()
        announcement = moved.thread.send.await_args
        assert announcement is not None
        assert "<@1>" in announcement.args[0]
        channel.thread.send.assert_not_awaited()

    async def test_an_addition_announces_the_batch_once(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A raid seats two quickness, so adding a third flexes the quickness
        # DPS onto their plain-DPS flex - a move of the batch's own, on top
        # of the promotion the check makes.
        event, occurrence = self.make_event(store, EventCategory.RAID)
        self.seat(store, occurrence, 1, EventRole.DPS)
        self.seat(
            store,
            occurrence,
            2,
            EventRole.QUICKNESS_DPS,
            (EventRole.DPS,),
        )
        self.seat(store, occurrence, 7, EventRole.QUICKNESS_HEAL)
        self.seat(store, occurrence, 6, EventRole.DPS, waitlisted=True)
        # 1 has left, so the check takes their seat back and the waitlist
        # moves up into it.
        fake_bot.guild = FakeGuild(
            {user_id: f"User {user_id}" for user_id in (2, 6, 7, 11)}
        )
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11],
        )
        channel.thread.send.reset_mock()
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.QUICKNESS_DPS)

        promoted = store.get_signup(occurrence.occurrence_id, 6)
        assert promoted is not None
        assert not promoted.waitlisted
        flexed = store.get_signup(occurrence.occurrence_id, 2)
        assert flexed is not None
        assert flexed.assigned_role is EventRole.DPS
        # One commander action says one thing about each member: the check's
        # promotion and the seating's flex arrive together, not one after the
        # other.
        assert channel.thread.send.await_count == 1

    async def test_stale_commander_role_is_normalized_after_category_change(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.FRACTAL)
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            [],
            [11],
        )
        self.change_event(store, event, category=EventCategory.DUNGEON)
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.QUICKNESS_HEAL)

        added = store.get_signup(occurrence.occurrence_id, 11)
        assert added is not None
        assert added.role is EventRole.DPS
        assert added.assigned_role is EventRole.DPS
        assert not added.waitlisted

    async def test_several_additions_send_one_merged_thread_ping(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A fractal seats one quickness in total, so seating a Quickness DPS
        # flexes the quickness healer onto their alacrity flex role. Two
        # additions must still read as the single edit the leader made.
        event, occurrence = self.make_event(store)
        self.seat(
            store,
            occurrence,
            1,
            EventRole.QUICKNESS_HEAL,
            flex_roles=(EventRole.ALACRITY_HEAL,),
        )
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11, 12],
        )
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.QUICKNESS_DPS)

        flexed = store.get_signup(occurrence.occurrence_id, 1)
        assert flexed is not None
        assert flexed.assigned_role is EventRole.ALACRITY_HEAL
        channel.thread.send.assert_awaited_once()
        send = channel.thread.send.await_args
        assert send is not None
        assert "<@1>" in send.args[0]

    async def test_a_plain_addition_leaves_the_thread_quiet(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        # Nobody already on the roster moved, so there is nothing to announce.
        channel.thread.send.assert_not_awaited()

    async def test_addition_requires_the_create_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = make_interaction(message=ephemeral_message())
        interaction.guild_id = 9876
        interaction.edit_original_response = AsyncMock()

        await view.pick(interaction, [11])

        assert store.get_signups(occurrence.occurrence_id) == []
        interaction.edit_original_response.assert_not_awaited()
        assert (
            "required role"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_addition_after_the_event_ended_changes_nothing(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        store.set_occurrence_start_time(
            occurrence.occurrence_id,
            datetime.now(UTC) - timedelta(hours=3),
        )
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11])

        assert store.get_signups(occurrence.occurrence_id) == []
        interaction.edit_original_response.assert_not_awaited()
        assert (
            "already ended"
            in interaction.response.edit_message.await_args.kwargs["content"]
        )

    async def test_addition_stops_when_the_event_ends_mid_loop(
        self,
        fake_bot: Any,
        store: EventStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The end check runs once before the loop, but seating a member awaits
        # Discord I/O, so the event can cross its end partway through.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()
        calls = {"count": 0}

        # False for the two picker re-checks and the first iteration, then
        # True: the event ends right after the first member is seated.
        def fake_ended(_event: Any, _occurrence: Any, _now: Any) -> bool:
            calls["count"] += 1
            return calls["count"] > 3

        monkeypatch.setattr(
            "gw2bot.events.views.roster.occurrence_has_ended",
            fake_ended,
        )

        await view.pick(interaction, [11, 12, 13])

        seated = store.get_signups(occurrence.occurrence_id)
        assert {signup.discord_user_id for signup in seated} == {11}
        kwargs = interaction.edit_original_response.await_args.kwargs
        # The edit session is void once the event ends, so no preview returns.
        assert kwargs["view"] is None
        assert "Added <@11> to the roster." in kwargs["content"]
        assert "The event ended before the rest could be added" in (
            kwargs["content"]
        )
        assert "<@12>, <@13> were left off." in kwargs["content"]
        assert "post is no longer available" not in kwargs["content"]

    async def test_addition_stops_when_the_occurrence_is_retired(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # Seating the first member refreshes the public message. A message that
        # has been deleted retires the occurrence as OVER, so the rest of the
        # batch must not be seated onto a roster nobody can see, nor sent a
        # link to a message that is gone.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12, 13])

        retired = store.get_occurrence(occurrence.occurrence_id)
        assert retired is not None
        assert retired.status is EventStatus.OVER
        seated = store.get_signups(occurrence.occurrence_id)
        assert {signup.discord_user_id for signup in seated} == {11}
        fake_bot.users[12].send.assert_not_awaited()
        fake_bot.users[13].send.assert_not_awaited()
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert "Added <@11> to the roster." in kwargs["content"]
        assert "<@12>, <@13> were left off." in kwargs["content"]
        # A retired occurrence is not a finished event, and saying so hides the
        # actionable part: the post the commander is looking for is gone.
        assert "This event's post is no longer available" in kwargs["content"]
        assert "ended before" not in kwargs["content"]

    async def test_addition_stops_when_another_leader_edits_the_category(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The category picks the capacity every seat is computed against, and
        # the edit that changes it re-seats the whole roster under the new one.
        # Seating the rest of the batch from the stale event would undo that
        # with the old capacity - here, role-less members onto a fractal.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)

        async def another_leaders_edit(**_fields: Any) -> None:
            # Lands while the first member is being seated: seat_signup
            # refreshes the public message partway through the batch.
            self.change_event(store, event, category=EventCategory.FRACTAL)

        channel.partial_message.edit = AsyncMock(
            side_effect=another_leaders_edit
        )
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12, 13])

        seated = store.get_signups(occurrence.occurrence_id)
        assert {signup.discord_user_id for signup in seated} == {11}
        fake_bot.users[12].send.assert_not_awaited()
        fake_bot.users[13].send.assert_not_awaited()
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert "Another leader changed this event" in kwargs["content"]
        assert "<@12>, <@13> were left off." in kwargs["content"]

    async def test_a_member_who_left_the_server_is_not_seated(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The picker, and the role step behind it, can sit open for minutes.
        # Seating someone who has left spends a roster slot on a member who
        # cannot see the event, and the thread add behind it fails quietly.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction(
            guild=FakeGuild({11: "Still Here"}),
        )

        await view.pick(interaction, [11, 12])

        seated = store.get_signups(occurrence.occurrence_id)
        assert {signup.discord_user_id for signup in seated} == {11}
        fake_bot.users[12].send.assert_not_awaited()
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Added <@11> to the roster." in content
        assert "<@12> has left the server, so they were not added." in content

    async def test_an_unresolvable_member_is_still_added(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Only a definite "not a member" may cost someone their seat: a lookup
        # that failed proves nothing, and refusing on it would block every
        # addition whenever Discord is unreachable.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        guild = FakeGuild({})
        guild.fetch_member = AsyncMock(side_effect=forbidden_error(50001))
        interaction = self.make_add_interaction(guild=guild)

        await view.pick(interaction, [11])

        assert store.get_signup(occurrence.occurrence_id, 11) is not None
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Added <@11> to the roster." in content
        assert "left the server" not in content

    async def test_the_last_seat_retiring_the_event_is_reported(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # Seating the only member refreshes the public message, which retires
        # the occurrence when that message is gone. No iteration is left to
        # notice, so without a final check the member is sent a link to the
        # deleted message and the commander gets an editable preview back.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        channel.partial_message.edit = AsyncMock(side_effect=not_found_error())
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11])

        assert store.get_signup(occurrence.occurrence_id, 11) is not None
        # Told they were added, but never pointed at a message that is gone.
        dm = fake_bot.users[11].send.await_args.args[0]
        assert dm == "<@42> added you to **Original Title**."
        assert "discord.com/channels" not in dm
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert "Added <@11> to the roster." in kwargs["content"]
        assert (
            "This event's post is no longer available" in kwargs["content"]
        )

    async def test_a_role_answered_for_the_old_category_is_refused(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The role step is answered against the category the picker opened
        # for. A headcount signup is always role-less, so a role chosen for
        # the old category must not ride through onto one.
        event, occurrence = self.make_event(store)
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            [],
            [11],
        )
        self.change_event(store, event, category=EventCategory.WVW)
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.DPS)

        assert store.get_signups(occurrence.occurrence_id) == []
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "changed this event's category" in kwargs["content"]
        assert kwargs["view"] is None

    async def test_an_event_deleted_while_notices_go_out_is_reported(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The notices are external deliveries, so /event delete can land while
        # they go out. Edit controls must not come back for a roster that has
        # since gone.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        deleter = FakeUser(11, "User 11")

        async def delete_during_delivery(_content: Any) -> None:
            store.delete_event(event.event_id)

        deleter.send = AsyncMock(side_effect=delete_during_delivery)
        fake_bot.users[11] = deleter
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11, 12])

        # The deletion cascaded 12's seat away mid-delivery, so they must not
        # be told they joined an event that no longer exists.
        fake_bot.users[12].send.assert_not_awaited()
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert kwargs["embeds"] == []
        assert "no longer available" in kwargs["content"]
        # The commander has to know 12 went untold.
        assert "<@12>, so they were not notified." in kwargs["content"]

    async def test_an_unsaved_category_change_is_saved_first(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The preview offers a category change, and the roster is seated
        # against the saved category. Adding under a pending change would ask
        # the wrong question - a headcount category skips the role step - and
        # the save behind it would rebalance those members into roles the
        # commander never picked.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        draft = self.make_draft(event, occurrence)
        draft.category = EventCategory.FRACTAL
        view = EventEditConfirmView(fake_bot, draft)
        interaction = self.make_add_interaction()

        await cast(Any, view.add_signups.callback)(interaction)

        assert store.get_signups(occurrence.occurrence_id) == []
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "has not been saved" in kwargs["content"]
        # The preview comes back, so Save changes is still one click away and
        # the pending change survives.
        assert isinstance(kwargs["view"], EventEditConfirmView)
        assert draft.category is EventCategory.FRACTAL

    async def test_the_saved_category_still_opens_the_picker(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The guard must only catch a *pending* change: an edit draft is
        # seeded from the stored event, so the ordinary case matches.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = EventEditConfirmView(
            fake_bot,
            self.make_draft(event, occurrence),
        )
        interaction = self.make_add_interaction()

        await cast(Any, view.add_signups.callback)(interaction)

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], AddSignupsView)

    async def test_a_seat_rebalanced_mid_write_is_reported_as_it_stands(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # A category edit landing while seat_signup awaits Discord re-seats the
        # roster under the new capacity, so the row the write returned can
        # describe a capacity that no longer applies. The summary must
        # describe the member as they now stand, not as they were written.
        from gw2bot.events.posting import rebalance_occurrence_roster

        event, occurrence = self.make_event(store)
        self.seat(store, occurrence, 1, EventRole.QUICKNESS_HEAL)
        for user_id in (2, 3, 4, 5):
            self.seat(store, occurrence, user_id, EventRole.DPS)
        role_view = AddSignupsRoleView(
            fake_bot,
            self.make_draft(event, occurrence),
            occurrence,
            event,
            store.get_signups(occurrence.occurrence_id),
            [11],
        )

        async def another_leaders_edit(**_fields: Any) -> None:
            # /event edit saving a category change does exactly this: store the
            # new category, then re-seat the roster against its capacity.
            widened = self.change_event(
                store,
                event,
                category=EventCategory.WVW,
            )
            rebalance_occurrence_roster(fake_bot, widened, occurrence)

        channel.partial_message.edit = AsyncMock(
            side_effect=another_leaders_edit
        )
        interaction = self.make_add_interaction()

        await role_view.pick(interaction, EventRole.DPS)

        # The fractal was full, so the write waitlisted them; the rebalance
        # onto a 50-seat category then seated them.
        seat = store.get_signup(occurrence.occurrence_id, 11)
        assert seat is not None
        assert not seat.waitlisted
        content = interaction.edit_original_response.await_args.kwargs[
            "content"
        ]
        assert "Added <@11> to the roster." in content
        assert "waitlist" not in content

    async def test_a_concurrent_change_is_reported_with_nobody_left_off(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        # The whole batch was applied, so there is nobody to name - but the
        # preview does not come back, so the commander still has to be told
        # why and that the roster may have moved under them.
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)

        async def another_leaders_edit(**_fields: Any) -> None:
            self.change_event(store, event, category=EventCategory.FRACTAL)

        channel.partial_message.edit = AsyncMock(
            side_effect=another_leaders_edit
        )
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11])

        assert store.get_signup(occurrence.occurrence_id, 11) is not None
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert kwargs["view"] is None
        assert "Added <@11> to the roster." in kwargs["content"]
        assert "Another leader changed this event" in kwargs["content"]
        # The moves this batch computed were against the old capacity, and the
        # edit announces its own rebalance, so nothing stale is posted.
        channel.thread.send.assert_not_awaited()

    async def test_a_picker_that_outlives_its_event_is_logged(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        store.delete_event(event.event_id)
        interaction = self.make_add_interaction()

        with caplog.at_level("DEBUG"):
            await view.pick(interaction, [11])

        assert "Roster addition picker outlived its target" in caplog.text

    async def test_addition_reports_a_deleted_event(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        store.delete_event(event.event_id)
        interaction = self.make_add_interaction()

        await view.pick(interaction, [11])

        interaction.edit_original_response.assert_not_awaited()
        assert (
            "no longer exists"
            in interaction.response.edit_message.await_args.kwargs["content"]
        )

    async def test_back_returns_to_the_edit_preview(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = self.make_event(store, EventCategory.WVW)
        view = self.make_add_view(fake_bot, event, occurrence)
        interaction = self.make_add_interaction()

        await add_back_button(view).callback(interaction)

        assert store.get_signups(occurrence.occurrence_id) == []
        kwargs = interaction.response.edit_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventEditConfirmView)

    async def test_addition_logging_keeps_the_event_out_of_the_log(
        self,
        fake_bot: Any,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        title = "SECRET EVENT TITLE"
        description = "SECRET EVENT DESCRIPTION"
        event = store.create_event(
            category=EventCategory.WVW,
            title=title,
            description=description,
            channel_id=1234,
            leader_discord_id=42,
            start_time=FAR_FUTURE,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        occurrence = store.create_occurrence(event.event_id, event.start_time)
        store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
        refetched = store.get_occurrence(occurrence.occurrence_id)
        assert refetched is not None
        fake_bot.dm_errors[12] = forbidden_error(50007)
        view = self.make_add_view(fake_bot, event, refetched)
        interaction = self.make_add_interaction()

        with caplog.at_level("DEBUG"):
            await view.pick(interaction, [11, 12])

        # The direct message carries the event title and a link to its message,
        # so neither the event nor the message body may reach the log.
        assert title not in caplog.text
        assert description not in caplog.text
        assert "discord.com/channels" not in caplog.text
        # The workflow still has to be traceable end to end.
        assert "Picked members to add" in caplog.text
        assert "Sending direct message" in caplog.text
        assert "Delivered direct message" in caplog.text
        assert "Could not deliver a direct message" in caplog.text
        assert "Applied roster addition" in caplog.text


def commander_click() -> Any:
    interaction = make_interaction(
        role_ids=(EVENT_CREATE_ROLE_ID,),
        message=ephemeral_message(),
    )
    interaction.edit_original_response = AsyncMock()
    return interaction


async def save_edit(fake_bot: Any, event: Any, **changes: Any) -> None:
    """Save an edit through the preview's own Save changes button."""
    draft = draft_from_event(event, ZoneInfo("UTC"))
    for name, value in changes.items():
        setattr(draft, name, value)
    await EventEditConfirmView(fake_bot, draft).save_changes.callback(
        commander_click()
    )


async def delete_through_confirmation(fake_bot: Any, event: Any) -> str:
    """Delete an event the way `/event delete` does, returning its reply."""
    interaction = commander_click()
    await EventDeleteConfirmView(fake_bot, event).delete.callback(interaction)
    return awaited_kwargs(interaction.edit_original_response)["content"]


async def open_restore(fake_bot: Any, event_id: int) -> dict[str, Any]:
    """Run `/event restore` as a commander, returning what it answered."""
    group = EventCommands(fake_bot)
    interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))
    await cast(Any, group.restore.callback)(group, interaction, event_id)
    sent = interaction.response.send_message.await_args
    assert sent is not None
    return {"content": sent.args[0], **sent.kwargs}


async def press_restore(view: Any) -> str:
    """Confirm a restore, returning what the confirmation was replaced with."""
    interaction = commander_click()
    await view.restore.callback(interaction)
    if interaction.edit_original_response.await_args is not None:
        return interaction.edit_original_response.await_args.kwargs["content"]
    return awaited_kwargs(interaction.response.edit_message)["content"]


class TestRestoreCommand:
    async def test_restore_rejects_users_without_the_create_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        await save_edit(fake_bot, event, title="Edited Title")
        group = EventCommands(fake_bot)
        interaction = make_interaction()

        await cast(Any, group.restore.callback)(
            group,
            interaction,
            event.event_id,
        )

        kwargs = awaited_kwargs(interaction.response.send_message)
        assert kwargs["ephemeral"] is True
        assert "view" not in kwargs
        assert store.get_event(event.event_id).title == "Edited Title"  # type: ignore[union-attr]

    async def test_restore_says_when_there_is_nothing_to_undo(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)

        answer = await open_restore(fake_bot, event.event_id)

        assert "nothing to restore" in answer["content"]
        assert "7 days" in answer["content"]
        assert "view" not in answer

    async def test_restore_autocomplete_lists_deleted_and_edited_events(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        edited, _ = make_posted_edit_event(store)
        await save_edit(fake_bot, edited, title="Renamed")
        deleted, _ = make_posted_edit_event(store)
        await delete_through_confirmation(fake_bot, deleted)
        untouched, _ = make_posted_edit_event(store)
        group = EventCommands(fake_bot)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        choices = await group.restorable_event_id_autocomplete(interaction, "")

        assert sorted(
            (choice.value, choice.name) for choice in choices
        ) == [
            (
                edited.event_id,
                f"[Fractal] Renamed — id {edited.event_id} (edited)",
            ),
            (
                deleted.event_id,
                f"[Fractal] Original Title — id {deleted.event_id} (deleted)",
            ),
        ]
        assert untouched.event_id not in {choice.value for choice in choices}
        # The title from before the edit still finds it.
        assert [
            choice.value
            for choice in await group.restorable_event_id_autocomplete(
                interaction,
                "original",
            )
        ] == [deleted.event_id, edited.event_id]

    async def test_restore_autocomplete_is_empty_without_the_role(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        await save_edit(fake_bot, event, title="Renamed")
        group = EventCommands(fake_bot)

        assert (
            await group.restorable_event_id_autocomplete(
                make_interaction(),
                "",
            )
            == []
        )


class TestUndoEventEdit:
    async def test_an_edit_saved_from_the_preview_can_be_undone(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
        moved = FAR_FUTURE + timedelta(days=2)
        await save_edit(
            fake_bot,
            event,
            title="Edited Title",
            start_time=moved,
            start_text=format_event_datetime(moved, ZoneInfo("UTC")),
        )
        channel.partial_message.edit.reset_mock()

        answer = await open_restore(fake_bot, event.event_id)

        assert "Undo the last edit to **Edited Title**" in answer["content"]
        assert "puts back its title and date & time" in answer["content"]
        assert "Original Title" in cast(str, answer["embed"].title)
        view = answer["view"]
        assert isinstance(view, EventRestoreConfirmView)

        result = await press_restore(view)

        assert "restored to how it was before its last edit" in result
        assert store.get_event(event.event_id) == event
        restored = store.get_occurrence(occurrence.occurrence_id)
        assert restored is not None
        assert restored.start_time == FAR_FUTURE
        channel.partial_message.edit.assert_awaited()
        # Only one edit can be undone, so the undo leaves nothing behind.
        assert store.get_snapshot(event.event_id) is None
        # Recorded as an undo, not as an edit somebody typed.
        content, (before, after) = fake_bot.notifications[-1]
        assert content == (
            f"<@42> undid the last edit to event **{event.event_id}**. "
            "Changed: Title, Date & Time."
        )
        assert "Edited Title" in (before.title or "")
        assert "Original Title" in (after.title or "")

    async def test_undo_puts_a_moved_series_run_back_by_the_edit(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The draft carries the run's start, not the series origin, so the
        # undo has to move both back by what the edit moved them.
        event, occurrence = make_posted_recurring_event(store)
        moved = SERIES_WEEK4 + timedelta(hours=2)
        await save_edit(
            fake_bot,
            event,
            start_time=moved,
            start_text=format_event_datetime(moved, ZoneInfo("UTC")),
        )
        edited = store.get_event(event.event_id)
        assert edited is not None
        assert edited.start_time == SERIES_ORIGIN + timedelta(hours=2)

        view = (await open_restore(fake_bot, event.event_id))["view"]
        await press_restore(view)

        assert store.get_event(event.event_id) == event
        restored = store.get_occurrence(occurrence.occurrence_id)
        assert restored is not None
        assert restored.start_time == SERIES_WEEK4

    async def test_an_undone_edit_cannot_be_undone_again(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        await save_edit(fake_bot, event, title="Edited Title")
        await press_restore(
            (await open_restore(fake_bot, event.event_id))["view"]
        )

        answer = await open_restore(fake_bot, event.event_id)

        assert "nothing to restore" in answer["content"]
        assert store.get_event(event.event_id).title == "Original Title"  # type: ignore[union-attr]

    async def test_an_event_that_has_started_keeps_its_edit(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_ongoing_edit_event(store)
        store.update_event(
            event_id=event.event_id,
            category=event.category,
            title="Renamed",
            description=event.description,
            channel_id=event.channel_id,
            leader_discord_id=event.leader_discord_id,
            start_time=event.start_time,
            duration_minutes=event.duration_minutes,
            repeat_frequency=event.repeat_frequency,
            repeat_days=event.repeat_days,
            remember_previous=True,
        )

        answer = await open_restore(fake_bot, event.event_id)

        assert "already started" in answer["content"]
        assert "view" not in answer
        assert store.get_event(event.event_id).title == "Renamed"  # type: ignore[union-attr]

    async def test_a_newer_edit_makes_the_open_confirmation_stale(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        await save_edit(fake_bot, event, title="First")
        view = (await open_restore(fake_bot, event.event_id))["view"]
        first = store.get_event(event.event_id)
        assert first is not None
        await save_edit(fake_bot, first, title="Second")

        result = await press_restore(view)

        assert "has changed since this was opened" in result
        assert store.get_event(event.event_id).title == "Second"  # type: ignore[union-attr]

    async def test_a_commander_can_leave_the_edit_in_place(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        await save_edit(fake_bot, event, title="Edited Title")
        view = (await open_restore(fake_bot, event.event_id))["view"]
        interaction = commander_click()

        await view.keep.callback(interaction)

        assert "Nothing was restored" in awaited_kwargs(
            interaction.response.edit_message
        )["content"]
        assert store.get_event(event.event_id).title == "Edited Title"  # type: ignore[union-attr]
        assert store.get_snapshot(event.event_id) is not None

    async def test_a_click_without_the_role_restores_nothing(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        await save_edit(fake_bot, event, title="Edited Title")
        view = (await open_restore(fake_bot, event.event_id))["view"]
        interaction = make_interaction(message=ephemeral_message())

        await view.restore.callback(interaction)

        sent = interaction.response.send_message.await_args
        assert sent is not None
        assert "required role" in sent.args[0]
        assert store.get_event(event.event_id).title == "Edited Title"  # type: ignore[union-attr]


class TestRestoreDeletedEvent:
    async def test_a_deleted_event_comes_back_with_its_roster(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_posted_edit_event(store)
        store.add_signup(
            occurrence_id=occurrence.occurrence_id,
            discord_user_id=11,
            role=EventRole.DPS,
            assigned_role=EventRole.DPS,
            flex_roles=(),
            waitlisted=False,
        )
        reply = await delete_through_confirmation(fake_bot, event)
        assert "/event restore" in reply

        answer = await open_restore(fake_bot, event.event_id)

        assert "Restore **Original Title**" in answer["content"]
        assert "with the 1 sign-up it had" in answer["content"]
        result = await press_restore(answer["view"])

        assert "was restored" in result
        assert "Its run is posted in <#1234>" in result
        assert store.get_event(event.event_id) == event
        [restored] = store.get_event_occurrences(event.event_id)
        assert restored.start_time == FAR_FUTURE
        assert restored.message_id == 555
        assert restored.needs_refresh is False
        assert [
            signup.discord_user_id
            for signup in store.get_signups(restored.occurrence_id)
        ] == [11]
        assert len(channel.sent) == 1
        assert store.get_snapshot(event.event_id) is None
        content, (embed,) = fake_bot.notifications[-1]
        assert content == (
            f"<@42> restored deleted event **{event.event_id}**."
        )
        assert embed.author.name == "Restored"
        assert "Original Title" in (embed.title or "")

    async def test_a_second_delete_confirmation_keeps_the_first_snapshot(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Two `/event delete` confirmations for one event, answered minutes
        # apart: the second finds the event gone and must not take the
        # restore the first one kept with it.
        event, _ = make_posted_edit_event(store)
        first = EventDeleteConfirmView(fake_bot, event)
        second = EventDeleteConfirmView(fake_bot, event)
        await first.delete.callback(commander_click())

        interaction = commander_click()
        await second.delete.callback(interaction)

        assert "/event restore" in awaited_kwargs(
            interaction.edit_original_response
        )["content"]
        answer = await open_restore(fake_bot, event.event_id)
        assert "Restore **Original Title**" in answer["content"]
        await press_restore(answer["view"])
        assert store.get_event(event.event_id) == event

    async def test_a_restored_run_the_bot_cannot_post_is_left_for_the_pass(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, _ = make_posted_edit_event(store)
        await delete_through_confirmation(fake_bot, event)
        view = (await open_restore(fake_bot, event.event_id))["view"]
        channel.send_error = forbidden_error(50013)

        result = await press_restore(view)

        assert "could not be posted yet" in result
        # The event is back even though its post is not, so it is recorded.
        assert fake_bot.notifications[-1][0] == (
            f"<@42> restored deleted event **{event.event_id}**."
        )
        [restored] = store.get_event_occurrences(event.event_id)
        assert restored.message_id is None
        assert restored.needs_refresh is True
        # The maintenance pass posts it once the bot can.
        await run_event_maintenance(fake_bot, datetime.now(UTC))
        reposted = store.get_occurrence(restored.occurrence_id)
        assert reposted is not None
        assert reposted.message_id == 555

    async def test_a_series_whose_lost_runs_finished_gets_its_next_run(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Whole minutes, because a series is seeded at its hour and minute.
        started = (datetime.now(UTC) - timedelta(hours=3)).replace(
            second=0,
            microsecond=0,
        )
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="Weekly clear",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=started,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(started.weekday(),),
        )
        store.create_occurrence(event.event_id, started)
        store.delete_event(event.event_id, remember=True)

        answer = await open_restore(fake_bot, event.event_id)

        assert "its next run is posted" in answer["content"]
        result = await press_restore(answer["view"])

        assert "Its run is posted in <#1234>" in result
        [seeded] = store.get_event_occurrences(event.event_id)
        assert seeded.start_time == started + timedelta(days=7)
        assert seeded.message_id == 555

    async def test_a_one_off_event_whose_run_is_over_is_not_offered(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        started = datetime.now(UTC) - timedelta(hours=3)
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
            leader_discord_id=42,
            start_time=started,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        store.create_occurrence(event.event_id, started)
        store.delete_event(event.event_id, remember=True)

        answer = await open_restore(fake_bot, event.event_id)

        assert "nothing left to restore" in answer["content"]
        assert "view" not in answer
        assert store.get_event(event.event_id) is None
        group = EventCommands(fake_bot)
        assert (
            await group.restorable_event_id_autocomplete(
                make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,)),
                "",
            )
            == []
        )

    async def test_deleting_finished_history_does_not_promise_a_restore(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # Every run is behind the event, so the deletion takes none of them
        # and there is nothing for a restore to post again.
        event, _, _ = make_event_with_history(store, upcoming=False)

        reply = await delete_through_confirmation(fake_bot, event)

        assert "was deleted" in reply
        assert "/event restore" not in reply


# A series in the far future: daily from January 30, 2107 at 20:00 UTC, with an
# end typed as a date alone on February 1, which lasts until 23:59 that day.
SERIES_END_START_TEXT = "01.30.2107 20:00,02.01.2107"
SERIES_END = datetime(2107, 2, 1, 23, 59, tzinfo=UTC)


def make_ending_series(
    store: EventStore,
    repeat_until: datetime | None,
) -> Any:
    event = store.create_event(
        category=EventCategory.FRACTAL,
        title="Short series",
        description="Bring food.",
        channel_id=1234,
        leader_discord_id=42,
        start_time=FAR_FUTURE,
        duration_minutes=90,
        repeat_frequency=RepeatFrequency.DAILY,
        repeat_days=(),
        repeat_until=repeat_until,
    )
    occurrence = store.create_occurrence(event.event_id, FAR_FUTURE)
    store.set_occurrence_message(occurrence.occurrence_id, 1234, 555, 777)
    stored = store.get_occurrence(occurrence.occurrence_id)
    assert stored is not None
    return event, stored


def reschedule_series_end(
    store: EventStore,
    event: Any,
    repeat_until: datetime | None,
) -> None:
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
        repeat_until=repeat_until,
    )


class TestSeriesEndInTheScheduleStep:
    def make_draft(self) -> EventDraft:
        return EventDraft(
            leader_discord_id=42,
            category=EventCategory.FRACTAL,
            title="Kitty Cleanup",
            description="Bring food.",
            channel_id=1234,
        )

    def submit(
        self,
        draft: EventDraft,
        text: str,
        repeats: str,
    ) -> EventScheduleModal:
        modal = EventScheduleModal(make_bot(), draft)
        modal.start_input._value = text
        modal.duration_input._value = "01:30"
        modal.repeat._values = [repeats]
        modal.mentee._values = ["no"]
        return modal

    def test_the_start_box_explains_the_end_and_has_room_for_it(
        self,
    ) -> None:
        modal = EventScheduleModal(make_bot(), self.make_draft())
        start = next(
            item
            for item in modal.children
            if isinstance(item, discord.ui.Label)
            and item.component is modal.start_input
        )

        assert start.description == EVENT_SCHEDULE_HINT
        longest = "01.30.2107 20:00 , 02.01.2107 20:00"
        assert modal.start_input.max_length is not None
        assert modal.start_input.max_length >= len(longest)

    async def test_a_repeating_event_keeps_the_end(self) -> None:
        draft = self.make_draft()
        modal = self.submit(draft, SERIES_END_START_TEXT, "yes")

        await modal.on_submit(make_interaction(message=ephemeral_message()))

        assert draft.start_time == FAR_FUTURE
        assert draft.repeat_until == SERIES_END

    async def test_an_end_on_a_one_off_event_is_refused_with_retry(
        self,
    ) -> None:
        draft = self.make_draft()
        modal = self.submit(draft, SERIES_END_START_TEXT, "no")
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.start_time is None
        assert draft.repeat_until is None
        assert interaction.response.send_message.await_args is not None
        text = interaction.response.send_message.await_args.args[0]
        assert "Only a repeating event" in text
        assert "Try again" in text

    async def test_an_end_before_the_start_is_refused(self) -> None:
        draft = self.make_draft()
        modal = self.submit(draft, "01.30.2107 20:00,01.29.2107", "yes")
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.start_time is None
        assert interaction.response.send_message.await_args is not None
        assert (
            "on or after"
            in interaction.response.send_message.await_args.args[0]
        )

    def test_the_preview_names_the_end(self) -> None:
        draft = replace(
            make_complete_draft(),
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_until=SERIES_END,
        )

        embeds, _ = build_event_preview(make_bot(), draft)

        assert "Repeats daily until 02.01.2107" in cast(
            str,
            embeds[1].description,
        )

    async def test_an_end_left_by_an_abandoned_repeat_step_is_not_posted(
        self,
    ) -> None:
        # "Yes, it repeats" keeps the end, but the frequency is the repeat
        # modal's to set. A preview completing the draft before then posts a
        # one-off event, which cannot carry an end.
        draft = self.make_draft()
        modal = self.submit(draft, SERIES_END_START_TEXT, "yes")
        await modal.on_submit(make_interaction(message=ephemeral_message()))

        assert draft.to_event().repeat_until is None

    async def test_posting_stores_the_end(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        draft = replace(
            make_complete_draft(),
            repeat_frequency=RepeatFrequency.DAILY,
            repeat_until=SERIES_END,
        )
        view = EventConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.followup.send = AsyncMock()

        await press_post(view, interaction)

        stored = store.get_event(1)
        assert stored is not None
        assert stored.repeat_until == SERIES_END


class TestSeriesEndInTheChangeFlow:
    def make_draft(
        self,
        repeat_frequency: RepeatFrequency = RepeatFrequency.DAILY,
    ) -> EventDraft:
        return replace(
            make_complete_draft(),
            start_text=FUTURE_START_TEXT,
            duration_text="01:30",
            repeat_frequency=repeat_frequency,
        )

    async def test_date_and_time_sets_the_end_on_a_repeating_event(
        self,
    ) -> None:
        draft = self.make_draft()
        modal = EventFieldEditModal(make_bot(), draft, "start")
        modal.field_input._value = SERIES_END_START_TEXT

        await modal.on_submit(make_interaction(message=ephemeral_message()))

        assert draft.start_time == FAR_FUTURE
        assert draft.repeat_until == SERIES_END
        assert draft.start_text == SERIES_END_START_TEXT

    async def test_date_and_time_removes_the_end(self) -> None:
        draft = replace(self.make_draft(), repeat_until=SERIES_END)
        modal = EventFieldEditModal(make_bot(), draft, "start")
        modal.field_input._value = FUTURE_START_TEXT

        await modal.on_submit(make_interaction(message=ephemeral_message()))

        assert draft.repeat_until is None

    async def test_date_and_time_refuses_an_end_on_a_one_off_event(
        self,
    ) -> None:
        draft = self.make_draft(RepeatFrequency.NONE)
        modal = EventFieldEditModal(make_bot(), draft, "start")
        modal.field_input._value = SERIES_END_START_TEXT
        interaction = make_interaction()

        await modal.on_submit(interaction)

        assert draft.repeat_until is None
        assert interaction.response.send_message.await_args is not None
        assert (
            "Only a repeating event"
            in interaction.response.send_message.await_args.args[0]
        )

    async def test_turning_the_repeat_off_clears_the_end(self) -> None:
        draft = replace(
            self.make_draft(),
            start_text=SERIES_END_START_TEXT,
            repeat_until=SERIES_END,
        )
        view = RepeatChoiceView(make_bot(), draft)

        await cast(Any, view.repeat_no.callback)(
            make_interaction(message=ephemeral_message())
        )

        assert draft.repeat_frequency is RepeatFrequency.NONE
        assert draft.repeat_until is None
        # Reopening Date & time must not show an end the event can no longer
        # take, which the modal would then refuse.
        assert draft.start_text == FUTURE_START_TEXT

    def test_editing_an_event_shows_its_end_after_the_start(
        self,
        store: EventStore,
    ) -> None:
        event, _ = make_ending_series(store, SERIES_END)

        draft = draft_from_event(event, ZoneInfo("UTC"))

        assert draft.start_text == SERIES_END_START_TEXT
        assert draft.repeat_until == SERIES_END

    async def test_saving_an_edit_stores_the_new_end(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, _ = make_ending_series(store, SERIES_END)
        draft = draft_from_event(event, ZoneInfo("UTC"))
        later = datetime(2107, 2, 10, 23, 59, tzinfo=UTC)
        draft.repeat_until = later
        view = EventEditConfirmView(fake_bot, draft)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.save_changes.callback(interaction)

        updated = store.get_event(event.event_id)
        assert updated is not None
        assert updated.repeat_until == later


class TestCancellingTheLastRunOfASeries:
    # Ends an hour after the first run starts, before the next day's run.
    LAST_RUN_END = FAR_FUTURE + timedelta(hours=1)

    async def test_cancel_offers_deletion_on_the_last_run(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, occurrence = make_ending_series(store, self.LAST_RUN_END)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.cancel.callback)(
            group, interaction, event.event_id
        )

        kwargs = interaction.response.send_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventDeleteConfirmView)
        assert (
            "last run before its repeat ends"
            in interaction.response.send_message.await_args.args[0]
        )
        assert store.get_occurrence(occurrence.occurrence_id) is not None

    async def test_cancel_still_calls_off_a_run_with_more_to_come(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        group = EventCommands(fake_bot)
        event, _ = make_ending_series(store, SERIES_END)
        interaction = make_interaction(role_ids=(EVENT_CREATE_ROLE_ID,))

        await cast(Any, group.cancel.callback)(
            group, interaction, event.event_id
        )

        kwargs = interaction.response.send_message.await_args.kwargs
        assert isinstance(kwargs["view"], EventCancelConfirmView)

    async def test_the_deletion_goes_ahead_on_the_last_run(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        event, occurrence = make_ending_series(store, self.LAST_RUN_END)
        view = EventDeleteConfirmView(
            fake_bot,
            event,
            only_while_final_run=True,
        )
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        assert store.get_event(event.event_id) is None
        assert store.get_occurrence(occurrence.occurrence_id) is None

    async def test_the_deletion_is_refused_once_the_end_moves_out(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_ending_series(store, self.LAST_RUN_END)
        view = EventDeleteConfirmView(
            fake_bot,
            event,
            only_while_final_run=True,
        )
        # An edit gives the series more runs while the confirmation is open.
        reschedule_series_end(store, event, SERIES_END)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.delete.callback(interaction)

        assert store.get_event(event.event_id) is not None
        assert store.get_occurrence(occurrence.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()
        assert interaction.edit_original_response.await_args is not None
        assert (
            "repeats now"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )

    async def test_cancelling_is_refused_once_the_end_moves_in(
        self,
        fake_bot: Any,
        store: EventStore,
        channel: FakeChannel,
    ) -> None:
        event, occurrence = make_ending_series(store, SERIES_END)
        view = EventCancelConfirmView(fake_bot, event, occurrence)
        # An edit pulls the end in to this run while the confirmation is open.
        reschedule_series_end(store, event, self.LAST_RUN_END)
        interaction = make_interaction(
            role_ids=(EVENT_CREATE_ROLE_ID,),
            message=ephemeral_message(),
        )
        interaction.edit_original_response = AsyncMock()

        await view.cancel_occurrence.callback(interaction)

        assert store.get_occurrence(occurrence.occurrence_id) is not None
        channel.partial_message.delete.assert_not_awaited()
        assert interaction.edit_original_response.await_args is not None
        assert (
            "repeat now ends with this occurrence"
            in interaction.edit_original_response.await_args.kwargs["content"]
        )


class TestSignupPromptsOnTheLastRun:
    def make_flow(
        self,
        fake_bot: Any,
        store: EventStore,
        repeat_until: datetime | None,
    ) -> SignupFlow:
        event, occurrence = make_ending_series(store, repeat_until)
        flow = SignupFlow(fake_bot, event, occurrence, 21)
        flow.role = EventRole.DPS
        return flow

    def make_flow_interaction(self) -> Any:
        interaction = make_interaction(message=ephemeral_message())
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def test_the_last_run_asks_nothing_about_later_runs(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = self.make_flow(
            fake_bot,
            store,
            FAR_FUTURE + timedelta(hours=1),
        )
        interaction = self.make_flow_interaction()

        await flow.continue_after_roles(interaction)

        # Straight to the seat: no remember-my-roles question, and no offer to
        # sign up automatically for runs that are not coming.
        assert store.get_signup(flow.occurrence.occurrence_id, 21) is not None
        interaction.edit_original_response.assert_awaited_once()
        await_args = interaction.edit_original_response.await_args
        assert await_args is not None
        assert "automatically" not in await_args.kwargs["content"]
        assert await_args.kwargs["view"] is None

    async def test_an_earlier_run_still_offers_automatic_sign_up(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        flow = self.make_flow(fake_bot, store, SERIES_END)
        interaction = self.make_flow_interaction()

        await flow.finalize(interaction)

        await_args = interaction.edit_original_response.await_args
        assert await_args is not None
        assert "automatically" in await_args.kwargs["content"]
        assert isinstance(await_args.kwargs["view"], AutoSignupChoiceView)


class TestUndoingASeriesEndEdit:
    async def test_an_edit_that_only_moved_the_end_can_be_undone(
        self,
        fake_bot: Any,
        store: EventStore,
    ) -> None:
        # The end is typed in the date & time box, so moving it alone is a
        # date & time change the undo has to see - not "nothing to undo".
        event, _ = make_ending_series(store, SERIES_END)
        later = datetime(2107, 2, 10, 23, 59, tzinfo=UTC)
        await save_edit(fake_bot, event, repeat_until=later)
        edited = store.get_event(event.event_id)
        assert edited is not None
        assert edited.repeat_until == later

        answer = await open_restore(fake_bot, event.event_id)

        assert "puts back its date & time" in answer["content"]
        await press_restore(answer["view"])
        restored = store.get_event(event.event_id)
        assert restored is not None
        assert restored.repeat_until == SERIES_END
