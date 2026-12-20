"""Announce a submitted commander application with a link to it.

The guild takes commander applications through a Google Form. A short Apps
Script on the form posts each submission's link to the bot's web site with a
shared secret, and the bot says in a channel that one came in. Nothing from
the application itself passes through: reviewers open the link, which only
the form's editors can read.
"""

from __future__ import annotations

import hmac
import logging
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import discord

from gw2bot.core.discord_utils import discord_failure_reason, log_discord_failure

if TYPE_CHECKING:
    from gw2bot.bot import Gw2Bot

LOGGER = logging.getLogger(__name__)

APPLICATION_ANNOUNCEMENT = "📝 **A new commander application was submitted.**"
# Far longer than any form or response address Google hands out, and short
# enough that the announcement always fits one Discord message.
MAX_LINK_LENGTH = 1000
_FORMS_HOST = "docs.google.com"
_FORMS_PATH = "/forms/"


def secret_matches(expected: str, supplied: str) -> bool:
    """Whether a request carried the configured secret, in constant time."""
    return hmac.compare_digest(
        expected.encode("utf-8"),
        supplied.encode("utf-8"),
    )


def application_link(value: object) -> str | None:
    """The link to announce, or None when it is not a Google Forms address.

    Only a link into Google Forms is relayed. The secret already says the
    request came from the form's script, but a link the bot posts is one
    members will click, so it is held to the one place applications live.
    """
    if not isinstance(value, str):
        return None
    link = value.strip()
    if not link or len(link) > MAX_LINK_LENGTH:
        return None
    if any(character.isspace() for character in link):
        return None
    try:
        parts = urlsplit(link)
    except ValueError:
        return None
    if (
        parts.scheme != "https"
        or parts.hostname != _FORMS_HOST
        or parts.port is not None
        or parts.username is not None
        or parts.password is not None
        or not parts.path.startswith(_FORMS_PATH)
    ):
        return None
    return link


async def relay_commander_application(bot: Gw2Bot, link: str) -> bool:
    """Post the announcement for one application; return whether it landed.

    The link is expected to have passed application_link already. Failures
    are logged here; the caller only reports them back to the form's script.
    """
    channel_id = bot._config.commander_application_channel_id
    if channel_id is None:
        LOGGER.debug(
            "Skipped a commander application with no channel to announce in"
        )
        return False
    try:
        channel = await bot.fetch_channel(channel_id)
        if (
            getattr(getattr(channel, "guild", None), "id", None)
            != bot._config.discord_command_guild_id
        ):
            raise discord.ClientException(
                "/settings channels commander_applications must name a "
                "channel in DISCORD_COMMAND_GUILD_ID"
            )
        send = getattr(channel, "send", None)
        if send is None:
            raise discord.ClientException(
                "/settings channels commander_applications must name a "
                "channel the bot can post in"
            )
        await send(
            f"{APPLICATION_ANNOUNCEMENT}\n{link}",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.DiscordException as exc:
        log_discord_failure(
            "Could not announce a commander application; reason=%s "
            "channel_id=%s required_permissions=view_channel,send_messages",
            exc,
            discord_failure_reason(exc),
            channel_id,
        )
        return False
    LOGGER.debug(
        "Announced a commander application; channel_id=%s link_characters=%s",
        channel_id,
        len(link),
    )
    return True
