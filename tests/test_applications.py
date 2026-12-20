import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import discord
import pytest

from factories import default_config, forbidden_error
from gw2bot.applications import (
    APPLICATION_ANNOUNCEMENT,
    application_link,
    relay_commander_application,
    secret_matches,
)

GUILD_ID = 5678
CHANNEL_ID = 4321
LINK = "https://docs.google.com/forms/d/form-id/edit#response=response-id"


class FakeChannel:
    def __init__(self, guild_id: int = GUILD_ID):
        self.guild = SimpleNamespace(id=guild_id)
        self.send = AsyncMock()


def make_bot(channel: Any, channel_id: int | None = CHANNEL_ID) -> Any:
    config = replace(
        default_config(),
        discord_command_guild_id=GUILD_ID,
        commander_application_channel_id=channel_id,
    )
    return cast(
        Any,
        SimpleNamespace(
            _config=config,
            fetch_channel=AsyncMock(return_value=channel),
        ),
    )


class TestApplicationLink:
    @pytest.mark.parametrize(
        "value",
        [
            LINK,
            "https://docs.google.com/forms/d/e/abc/viewform",
            f"  {LINK}  ",
        ],
    )
    def test_a_google_forms_link_is_accepted(self, value: str) -> None:
        assert application_link(value) == value.strip()

    @pytest.mark.parametrize(
        "value",
        [
            None,
            42,
            "",
            "http://docs.google.com/forms/d/x",
            "https://docs.google.com/document/d/x",
            "https://docs.google.com.evil.example/forms/d/x",
            "https://user@docs.google.com/forms/d/x",
            "https://docs.google.com:8443/forms/d/x",
            "https://docs.google.com/forms/d/x\n@everyone",
            "https://docs.google.com/forms/" + "x" * 2000,
        ],
    )
    def test_anything_else_is_refused(self, value: object) -> None:
        assert application_link(value) is None


class TestSecretMatches:
    def test_only_the_exact_secret_matches(self) -> None:
        assert secret_matches("a" * 40, "a" * 40)
        assert not secret_matches("a" * 40, "a" * 39)
        assert not secret_matches("a" * 40, "")


class TestRelayCommanderApplication:
    async def test_announces_the_link_without_pinging_anyone(self) -> None:
        channel = FakeChannel()
        bot = make_bot(channel)

        assert await relay_commander_application(bot, LINK) is True

        bot.fetch_channel.assert_awaited_once_with(CHANNEL_ID)
        call = channel.send.await_args
        assert call is not None
        assert call.args[0] == f"{APPLICATION_ANNOUNCEMENT}\n{LINK}"
        allowed = call.kwargs["allowed_mentions"]
        assert allowed.everyone is False
        assert allowed.roles is False
        assert allowed.users is False

    async def test_nothing_is_sent_without_a_channel(self) -> None:
        channel = FakeChannel()
        bot = make_bot(channel, channel_id=None)

        assert await relay_commander_application(bot, LINK) is False
        bot.fetch_channel.assert_not_awaited()

    async def test_a_channel_in_another_server_is_refused(self) -> None:
        channel = FakeChannel(guild_id=999)
        bot = make_bot(channel)

        assert await relay_commander_application(bot, LINK) is False
        channel.send.assert_not_awaited()

    async def test_a_refused_send_is_logged_without_the_link(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        channel = FakeChannel()
        channel.send.side_effect = forbidden_error(50013)
        bot = make_bot(channel)

        with caplog.at_level(logging.DEBUG):
            assert await relay_commander_application(bot, LINK) is False

        assert "missing_permissions" in caplog.text
        assert "response-id" not in caplog.text

    async def test_an_unreachable_channel_is_reported(self) -> None:
        bot = make_bot(FakeChannel())
        bot.fetch_channel.side_effect = discord.NotFound(
            cast(Any, SimpleNamespace(status=404, reason="Not Found")),
            "Unknown Channel",
        )

        assert await relay_commander_application(bot, LINK) is False
