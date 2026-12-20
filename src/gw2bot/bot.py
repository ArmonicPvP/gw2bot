from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Coroutine, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from sqlalchemy.exc import SQLAlchemyError

from gw2bot import notifications
from gw2bot.gw2 import (
    guild_log,
    guild_stash,
    guild_storage,
    member_count,
)
from gw2bot.applications import relay_commander_application
from gw2bot.config import (
    NOTIFICATION_CHANNEL_SETTING,
    BootstrapConfig,
    Config,
    missing_configuration_message,
)
from gw2bot.core.discord_utils import require_role, send_interaction_notice
from gw2bot.events import scheduler as event_scheduler
from gw2bot.events.commands import EventCommands
from gw2bot.events.formatting import calendar_link
from gw2bot.events.store import EventStore
from gw2bot.events.views import (
    EventSettingsButton,
    EventSignOutButton,
    EventSignUpButton,
)
from gw2bot.gold.commands import GoldCommands
from gw2bot.help import HelpPageButton, create_help_command
from gw2bot.gw2.guild_members import GuildMemberCache, TrialMemberReportEntry
from gw2bot.gw2.api import Gw2ApiClient
from gw2bot.notifications.poll_status import PollStatusTracker
from gw2bot.polls import PollCommands, PollStore, PollVoteSelect
from gw2bot.polls import closing as poll_closing
from gw2bot.profit.commands import ProfitCommands
from gw2bot.profit.service import ProfitService
from gw2bot.profit.store import ProfitStore
from gw2bot.raffle import (
    RaffleAudit,
    RaffleContribution,
    RaffleResult,
    RaffleRunSummary,
    RaffleStore,
    RaffleTotal,
)
from gw2bot.raffle import reports as raffle_reports
from gw2bot.core.logging_setup import SecretRegistry
from gw2bot.raffle.commands import RaffleCommands
from gw2bot.roster.commands import RosterCommands
from gw2bot.raffle.views import (
    RaffleAuditRangesButton,
    RaffleContributionReportButton,
    RaffleLeaderboardButton,
    RaffleTicketsListButton,
)
from gw2bot.invites import (
    PendingInvites,
    build_pending_invite_entries,
    build_pending_invite_messages,
    create_pending_command,
    handle_pending_command,
)
from gw2bot.settings.commands import SettingsCommands
from gw2bot.settings.composition import compose_from_store
from gw2bot.settings.crypto import SettingsCipher
from gw2bot.settings.definitions import SettingDefinition, setting_key
from gw2bot.settings.migration import (
    legacy_variables_present,
    seed_event_ping_roles,
)
from gw2bot.settings.store import SettingsStore
from gw2bot.trials.commands import (
    create_check_command,
    create_track_command,
    handle_check_command,
    handle_track_command,
    track_member_autocomplete,
)
from gw2bot.trials.forum import (
    apply_trial_forum_in_review_tag,
    refresh_trial_forum_index,
    resolve_trial_forum_tags,
)
from gw2bot.trials.reports import (
    TrialForumMatches,
    build_trial_report_messages,
    check_overdue_trials,
    poll_overdue_trials,
    resolve_trial_forum_matches,
    resolve_trial_member_discord_statuses,
)

if TYPE_CHECKING:
    from gw2bot.web.server import WebServer

LOGGER = logging.getLogger(__name__)

# How often every member's Trading Post data is read in the background, and
# how long that pass waits after startup before its first run. Daily is the
# right beat: the collections a report needs change slowly, and the page's
# Load button covers a member who wants the last few minutes as well.
PROFIT_SYNC_INTERVAL_SECONDS = 24 * 60 * 60
PROFIT_SYNC_STARTUP_DELAY_SECONDS = 60


def _bootstrap_from(config: Config) -> BootstrapConfig:
    """Recover the bootstrap half of a Config that was handed over whole.

    Only used when a caller builds a bot from a Config alone - the tests, and
    anything embedding the bot - so a settings change still has the values it
    must recompose on top of.
    """
    return BootstrapConfig(
        discord_token=config.discord_token,
        discord_command_guild_id=config.discord_command_guild_id,
        debug=config.debug,
        raffle_db_path=config.raffle_db_path,
        gw2_api_base_url=config.gw2_api_base_url,
        web_enabled=config.web_enabled,
        web_port=config.web_port,
    )


class Gw2Bot(discord.Client):
    def __init__(
        self,
        config: Config,
        *,
        bootstrap: BootstrapConfig | None = None,
        settings_store: SettingsStore | None = None,
        secrets: SecretRegistry | None = None,
    ):
        intents = discord.Intents.none()
        # Discord.py needs the guild role cache to resolve interaction member roles.
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self._config = config
        # Kept so a settings change can be recomposed onto the same bootstrap
        # values rather than re-read from an environment that no longer owns
        # them.
        self._bootstrap = _bootstrap_from(config) if bootstrap is None else bootstrap
        # Tested against None rather than truthiness: an empty SecretRegistry
        # is falsy, and replacing one would leave the formatter holding a
        # registry nothing ever registers into.
        self._secrets = SecretRegistry() if secrets is None else secrets
        self._settings_store = (
            SettingsStore(
                config.raffle_db_path,
                SettingsCipher.for_database(config.raffle_db_path),
            )
            if settings_store is None
            else settings_store
        )
        # Seeded outside that choice on purpose. A caller that built the
        # registry for the formatter need not have known which Config fields
        # hold credentials, and registering is idempotent and one-way, so
        # doing it here costs nothing and cannot be forgotten.
        self._secrets.update(
            (
                config.gw2_api_key,
                config.discord_token,
                config.discord_oauth_client_secret,
                config.web_session_secret,
                config.commander_application_secret,
            )
        )
        self._session: aiohttp.ClientSession | None = None
        self._poll_tasks: list[asyncio.Task[None]] = []
        self._notification_channel: Any | None = None
        self._raffle_contribution_channel: Any | None = None
        self._feast_notification_user: Any | None = None
        self._feast_counts: dict[int, int] | None = None
        self._legacy_variables_announced = False
        self._poll_status = PollStatusTracker(self._secrets)
        self._raffle_store = RaffleStore(config.raffle_db_path, config.gw2_guild_id)
        self._event_store = EventStore(config.raffle_db_path)
        self._poll_store = PollStore(config.raffle_db_path)
        # WEB_ENABLED is bootstrap-only, so turning the calendar on or off is
        # a restart rather than a settings change: the events already posted
        # are reconciled here as well as on a live change, or their calendar
        # links would name one that has moved until each one's status does.
        self._event_store.reconcile_posted_footers(
            calendar_link(config)
        )
        # A release that changes what every post shows re-renders the ones
        # already up once, rather than leaving each on the old layout until
        # its status next moves.
        self._event_store.reconcile_posted_render_revision()
        self._profit_store = ProfitStore(
            config.raffle_db_path,
            self._settings_store.cipher,
            self._secrets,
        )
        self._event_timezone = ZoneInfo(config.event_timezone)
        self._api: Gw2ApiClient | None = None
        self._profit_service: ProfitService | None = None
        self._web_server: WebServer | None = None
        self._guild_members: GuildMemberCache | None = None
        self._last_guild_member_count: int | None = None
        self._last_pending_guild_invite_count: int | None = None
        self._last_topic_update_failure: str | None = None
        self._ready_announced = False
        self.tree = app_commands.CommandTree(self)
        self.tree.add_command(RaffleCommands(self))
        self.tree.add_command(SettingsCommands(self))
        self.tree.add_command(EventCommands(self))
        self.tree.add_command(RosterCommands(self))
        self.tree.add_command(GoldCommands(self))
        self.tree.add_command(ProfitCommands(self))
        self.tree.add_command(PollCommands(self))
        self.tree.add_command(self._create_check_command())
        self.tree.add_command(self._create_track_command())
        self.tree.add_command(self._create_pending_command())
        self.tree.add_command(create_help_command(self))
        # Rebuild raffle audit pager buttons from their custom_ids so old
        # audit messages keep paging after view timeouts and restarts.
        self.add_dynamic_items(RaffleAuditRangesButton)
        # The raffle ticket, leaderboard and contribution report pagers reload
        # their rows on click, so their arrows keep working for as long as the
        # message is on screen instead of dying with a view timeout.
        self.add_dynamic_items(
            RaffleTicketsListButton,
            RaffleLeaderboardButton,
            RaffleContributionReportButton,
        )
        # Event signup buttons live on long-lived event messages and must
        # keep working after view timeouts and bot restarts.
        self.add_dynamic_items(
            EventSignUpButton,
            EventSignOutButton,
            EventSettingsButton,
        )
        # The /help page arrows rebuild the clicker's pages on each press, so
        # they too keep working for as long as the reply is on screen.
        self.add_dynamic_items(HelpPageButton)
        # A poll's dropdown has to keep taking votes until /poll end, however
        # long that is and however many restarts fall in between.
        self.add_dynamic_items(PollVoteSelect)

    async def setup_hook(self) -> None:
        LOGGER.debug("Initializing HTTP session and GW2 API client")
        timeout = aiohttp.ClientTimeout(total=30)
        self._session = aiohttp.ClientSession(timeout=timeout)
        self._profit_service = ProfitService(
            self._profit_store,
            self._session,
            self._config.gw2_api_base_url,
        )
        self._log_disabled_features()
        self._log_legacy_variables()
        self._rebuild_gw2_api_client()
        await self._sync_commands()
        self._reconcile_poll_tasks()
        await self._reconcile_web_server()

    def _rebuild_gw2_api_client(self) -> None:
        """Point the API client and roster cache at the current credentials.

        Both capture the key and guild id they were built with, so a change to
        either has to replace them rather than let the old pair keep polling.
        """
        api_key = self._config.gw2_api_key
        guild_id = self._config.gw2_guild_id
        if self._session is None or api_key is None or guild_id is None:
            self._api = None
            self._guild_members = None
            LOGGER.debug("Guild Wars 2 API client not built; credentials unset")
            return
        self._api = Gw2ApiClient(
            self._session,
            self._config.gw2_api_base_url,
            api_key,
        )
        self._guild_members = GuildMemberCache(
            self._api,
            guild_id,
            self._config.guild_member_cache_seconds,
        )
        self._guild_members.start_background_refresh()
        LOGGER.debug("Guild Wars 2 API client and guild member cache rebuilt")

    def _wanted_poll_tasks(self) -> dict[str, Callable[[], Coroutine[Any, Any, None]]]:
        """The pollers this configuration should be running, by task name."""
        gw2_api_enabled = self._config.gw2_api_enabled
        notifications_enabled = self._config.notifications_enabled
        wanted: dict[str, Callable[[], Coroutine[Any, Any, None]]] = {
            "gw2-raffle-contribution-poller": self._poll_raffle_contributions,
            "gw2-event-scheduler": self._poll_event_updates,
            # Closes polls whose end time has passed. Polls need nothing
            # optional configured, so it always runs.
            "gw2-poll-closer": self._poll_scheduled_poll_closings,
            # Members supply their own Trading Post keys, so this runs
            # whatever the guild-wide GW2 settings are. With nobody signed up
            # it costs one query a day and does nothing.
            "gw2-profit-sync": self._poll_profit_sync,
        }
        if gw2_api_enabled:
            # These read the GW2 API on every pass, so without a key and a
            # guild id they have nothing to poll.
            wanted["gw2-guild-storage-poller"] = self._poll_guild_storage
            wanted["gw2-guild-stash-poller"] = self._poll_guild_stash
            wanted["gw2-guild-log-poller"] = self._poll_guild_log
        if gw2_api_enabled and notifications_enabled:
            # Both read the GW2 API and exist only to write to the
            # notification channel, so either half being unset stops them.
            wanted["gw2-overdue-trial-poller"] = self._poll_overdue_trials
            wanted["gw2-guild-member-count-topic-poller"] = (
                self._poll_guild_member_count_topic
            )
        return wanted

    def _reconcile_poll_tasks(self, restart: frozenset[str] = frozenset()) -> list[str]:
        """Start the pollers this configuration wants and stop the rest.

        Run at startup and again whenever /settings changes something a poller
        depends on, so enabling a feature no longer waits for a restart.
        Names in ``restart`` are cancelled even when they are still wanted,
        which is how a poller that captured a credential picks up a new one.
        """
        wanted = self._wanted_poll_tasks()
        running = {
            task.get_name(): task
            for task in self._poll_tasks
            if not task.done()
        }
        changed: list[str] = []
        for name, task in running.items():
            if name in wanted and name not in restart:
                continue
            task.cancel()
            changed.append(name)
        surviving = [
            task
            for name, task in running.items()
            if name in wanted and name not in restart
        ]
        for name, factory in wanted.items():
            if name in running and name not in restart:
                continue
            surviving.append(asyncio.create_task(factory(), name=name))
            if name not in changed:
                changed.append(name)
        self._poll_tasks = surviving
        LOGGER.debug(
            "Reconciled background poll tasks; running=%s changed=%s",
            len(surviving),
            sorted(changed),
        )
        return sorted(changed)

    async def _reconcile_web_server(self, restart: bool = False) -> str | None:
        """Bring the calendar up, down, or back up on new settings.

        Returns what to tell the caller, or None when nothing changed, so
        /settings names the calendar only when it actually moved - and says so
        plainly when it tried to start and could not, rather than reporting a
        restart that left the calendar offline.
        """
        wanted = self._config.web_calendar_enabled
        running = self._web_server is not None
        if wanted and running and not restart:
            return None
        if running:
            assert self._web_server is not None
            await self._web_server.stop()
            self._web_server = None
            LOGGER.debug("Web calendar stopped")
            if not wanted:
                return "the web calendar (stopped)"
        if not wanted:
            LOGGER.debug(
                "Web calendar disabled; web_enabled=%s missing_settings=%s",
                self._config.web_enabled,
                ", ".join(self._config.missing_web_settings) or "none",
            )
            return None
        if self._session is None:
            return None
        # Imported lazily so the web layer only loads when enabled.
        from gw2bot.web.server import WebServer

        web_server = WebServer(self, self._config, self._session)
        try:
            await web_server.start()
        except OSError as exc:
            # The calendar is an optional read-only extra. A port conflict
            # must not cost the guild its raffles, trials and events, so
            # log loudly and carry on without it - but the caller has to hear
            # that it is off, not that it was restarted.
            LOGGER.error(
                "Could not start the web calendar; the bot continues "
                "without it; port=%s error_type=%s",
                self._config.web_port,
                type(exc).__name__,
            )
            return (
                "the web calendar — but it could not be started, so it is "
                "offline; check the console log"
            )
        self._web_server = web_server
        LOGGER.debug("Web calendar started; port=%s", self._config.web_port)
        return "the web calendar"

    @property
    def settings_store(self) -> SettingsStore:
        return self._settings_store

    @property
    def secrets(self) -> SecretRegistry:
        return self._secrets

    @property
    def profit_store(self) -> ProfitStore:
        return self._profit_store

    @property
    def profit_service(self) -> ProfitService | None:
        return self._profit_service

    async def apply_settings_change(self, changed: set[str]) -> list[str]:
        """Reload the configuration and reconcile whatever captured a value.

        Most of the bot reads ``self._config`` when it needs something, so
        swapping the frozen Config makes those reads live for free. Only the
        things that cache or capture a value need touching, and only those
        named here. The return value is what /settings reports back, so it
        lists what was actually restarted rather than everything considered.
        """
        LOGGER.debug("Applying settings change; fields=%s", sorted(changed))
        self._config = compose_from_store(self._bootstrap, self._settings_store)
        # A credential set while the bot is running has to be redacted by the
        # handler that is already installed, so it is registered before
        # anything can log it.
        self._secrets.update(
            (
                self._config.gw2_api_key,
                self._config.discord_oauth_client_secret,
                self._config.web_session_secret,
                self._config.commander_application_secret,
            )
        )
        restarted: list[str] = []
        restart_tasks: set[str] = set()

        if changed & {"gw2_api_key", "gw2_guild_id", "guild_member_cache_seconds"}:
            if self._guild_members is not None:
                await self._guild_members.close()
            self._rebuild_gw2_api_client()
            restarted.append("the Guild Wars 2 API client")
            # Both pollers read the guild id once before their loop, so a new
            # one only reaches them through a fresh task.
            restart_tasks |= {
                "gw2-guild-storage-poller",
                "gw2-guild-stash-poller",
                "gw2-guild-log-poller",
            }

        # Each loop reads its interval when it next sleeps, but one already
        # sleeping on the old value will not wake early - so lowering a long
        # interval would not take effect for as long as the old one had left.
        if "poll_interval_seconds" in changed:
            restart_tasks.add("gw2-guild-storage-poller")
            restart_tasks.add("gw2-guild-stash-poller")
        if "guild_log_poll_interval_seconds" in changed:
            restart_tasks.add("gw2-guild-log-poller")

        if "gw2_guild_id" in changed:
            self._raffle_store.bind_guild(self._config.gw2_guild_id)

        if changed & {"trial_forum_channel_id", "trial_accepted_tag_id"}:
            # The index is a persistent cache of one forum's accepted posts,
            # and refreshes are incremental against a watermark: a later run
            # only re-reads recently active threads and never revisits the
            # rest. Rows indexed from the old forum or the old tag would
            # therefore survive and keep matching accounts in /check and the
            # overdue report, so the cache is dropped and the next refresh
            # rebuilds it cold.
            self._raffle_store.clear_trial_forum_index()
            restarted.append("the Trial application index")

        if "discord_notification_channel_id" in changed:
            self._notification_channel = None
            # The topic-update suppression is keyed on the failure signature,
            # not on the channel, so a new destination that fails the same way
            # as the old one would be silently swallowed - leaving only the
            # earlier log, naming the channel nobody is using any more.
            self._last_topic_update_failure = None
            restarted.append("the notification channel")

        if "raffle_contribution_channel_id" in changed:
            self._raffle_contribution_channel = None
            restarted.append("the raffle contribution channel")

        if "discord_feast_notification_user_id" in changed:
            self._feast_notification_user = None

        # A post linking a calendar that is no longer served - or not linking
        # one that now is - is only corrected when the message is re-rendered,
        # and the maintenance pass will not do that on its own for an event
        # whose status has not moved. The store compares the address the posts
        # were rendered with, so this covers exactly the changes that move it.
        marked = self._event_store.reconcile_posted_footers(
            calendar_link(self._config)
        )
        if marked:
            restarted.append(f"the calendar link of {marked} posted event(s)")

        if "event_timezone" in changed:
            self._event_timezone = ZoneInfo(self._config.event_timezone)
            restarted.append("the event timezone")

        changed_tasks = self._reconcile_poll_tasks(frozenset(restart_tasks))
        if changed_tasks:
            restarted.append(f"{len(changed_tasks)} background task(s)")

        # The calendar captures its credentials and caches per-user role
        # answers, so both a credential change and a role change need it
        # rebuilt rather than merely reconfigured. The events page also caches
        # who holds the event-creation role, to list them as commanders.
        web_fields = {
            "web_base_url",
            "discord_oauth_client_id",
            "discord_oauth_client_secret",
            "web_session_secret",
            "web_session_ttl_seconds",
            "food_page_role_id",
            "roster_page_role_id",
            "gold_page_role_id",
            "events_page_role_id",
            "raffle_draw_role_id",
            "event_create_role_id",
        }
        web_outcome = await self._reconcile_web_server(bool(changed & web_fields))
        if web_outcome is not None:
            restarted.append(web_outcome)

        # The roster page's pending invites are cached for a few minutes, and
        # a server that was not rebuilt above still holds a list read from the
        # old guild and matched against the old forum. It is dropped after the
        # reconcile, so a rebuilt server is not asked about a cache it never
        # had.
        if (
            self._web_server is not None
            and changed
            & {
                "gw2_api_key",
                "gw2_guild_id",
                "trial_forum_channel_id",
                "trial_accepted_tag_id",
            }
        ):
            self._web_server.clear_pending_invites()
            restarted.append("the pending invite list")

        LOGGER.debug(
            "Applied settings change; fields=%s restarted=%s",
            sorted(changed),
            restarted,
        )
        return restarted

    def _log_legacy_variables(
        self,
        env: Mapping[str, str] | None = None,
    ) -> tuple[str, ...]:
        """Warn about environment variables the settings have taken over.

        The bot cannot edit the operator's .env, so the only thing it can do
        about a stale variable is say so on every startup until it is removed.
        The values are never named, only the variables.
        """
        present = legacy_variables_present(os.environ if env is None else env)
        if not present:
            LOGGER.debug("No legacy configuration variables are set")
            return ()
        LOGGER.warning(
            "These environment variables no longer configure the bot and are "
            "ignored; set the values with /settings and remove the variables "
            "from the environment: %s",
            ", ".join(present),
        )
        return present

    def _log_disabled_features(self) -> None:
        missing_gw2 = self._config.missing_gw2_api_settings
        if missing_gw2:
            LOGGER.warning(
                "Guild Wars 2 features are disabled because %s %s not set: "
                "Guild Storage polling, feast stock alerts, guild log polling, "
                "guild join, leave, invite and rank-change notifications, "
                "gold withdrawal notifications, raffle deposit tracking, the "
                "guild bank ledger and the stash poll that anchors it, the "
                "overdue Trial member report, the "
                "guild member count channel description and the roster "
                "history it records, the pending invite report behind "
                "/pending and the roster page's Pending invites section, and "
                "guild member "
                "lookups in /raffle, /check and /track",
                ", ".join(f"/settings {name}" for name in missing_gw2),
                "is" if len(missing_gw2) == 1 else "are",
            )
        if not self._config.notifications_enabled:
            LOGGER.warning(
                "Notification channel delivery is disabled because %s is not "
                "set: no guild membership, gold withdrawal, raffle audit, "
                "feast stock or Trial "
                "member message is delivered there, the guild member count "
                "channel description is not updated and the roster history "
                "records no counts, and the diag previews do "
                "not run; the guild bank ledger and the raffle contribution "
                "channel are unaffected",
                f"/settings {NOTIFICATION_CHANNEL_SETTING}",
            )
        missing_applications = (
            self._config.missing_commander_application_settings
        )
        if len(missing_applications) == 1:
            # Only one of the two is set, so somebody started on the relay
            # and the form's submissions are being refused.
            LOGGER.warning(
                "The commander application relay is disabled because %s is "
                "not set: submissions from the form are refused",
                f"/settings {missing_applications[0]}",
            )
        elif not missing_applications and not self._config.web_calendar_enabled:
            LOGGER.warning(
                "The commander application relay is configured but the web "
                "site is not running, so the form has nowhere to send "
                "submissions: set WEB_ENABLED=true and the web settings"
            )
        missing_web = self._config.missing_web_settings
        if self._config.web_enabled and missing_web:
            # WEB_ENABLED asked for the calendar, so silence here would leave
            # an operator watching a port that never answers. The debug line
            # in _reconcile_web_server covers the case nobody asked for.
            LOGGER.warning(
                "The web calendar is disabled because %s %s not set, even "
                "though WEB_ENABLED is true: the calendar, the feast usage "
                "page, the roster history, the gold history and the personal "
                "profit dashboard are not served and nothing listens on port %s",
                ", ".join(f"/settings {name}" for name in missing_web),
                "is" if len(missing_web) == 1 else "are",
                self._config.web_port,
            )

    @property
    def gw2_api_enabled(self) -> bool:
        return self._config.gw2_api_enabled

    async def reject_without_gw2_api(
        self,
        interaction: discord.Interaction,
        action: str,
    ) -> bool:
        """Tell a caller how to enable a command that needs the GW2 API."""
        missing = self._config.missing_gw2_api_settings
        if not missing:
            return False
        LOGGER.warning(
            "Rejected %s from Discord user %s; unset settings: %s",
            action,
            getattr(getattr(interaction, "user", None), "id", "unknown"),
            ", ".join(missing),
        )
        delivered = await send_interaction_notice(
            interaction,
            missing_configuration_message(missing),
        )
        LOGGER.debug(
            "Reported disabled command configuration; action=%s delivered=%s",
            action,
            delivered,
        )
        return True

    async def close(self) -> None:
        LOGGER.debug("Closing bot and cancelling %s poll tasks", len(self._poll_tasks))
        for task in self._poll_tasks:
            task.cancel()
        await asyncio.gather(*self._poll_tasks, return_exceptions=True)
        if self._web_server is not None:
            await self._web_server.stop()
        if self._guild_members is not None:
            await self._guild_members.close()
        if self._session is not None:
            await self._session.close()
        self._raffle_store.close()
        self._event_store.close()
        self._poll_store.close()
        self._profit_store.close()
        self._settings_store.close()
        await super().close()

    async def on_ready(self) -> None:
        LOGGER.info("Discord bot connected as %s", self.user)
        # Ahead of the once-per-start gate below, so a seed that had to wait
        # for the server is retried on the next connection. Its marker makes
        # every call after the first a no-op.
        await self._seed_event_ping_roles()
        if self._ready_announced:
            return
        LOGGER.info("GW2 bot connected to Discord. %s", self._startup_status())
        self._ready_announced = True
        await self._announce_legacy_variables()

    async def _seed_event_ping_roles(self) -> None:
        """Carry the roles events pinged by name over to /settings, once.

        It needs the server's roles, which are only certain to be cached once
        the bot is ready. A server that is not cached yet is left for the next
        connection rather than seeded empty, which would record the seed as
        done and lose every role it should have carried over.
        """
        guild = self.get_guild(self._config.discord_command_guild_id)
        if guild is None:
            LOGGER.debug(
                "Cannot seed /settings roles event_ping without the command "
                "server; retrying on the next connection"
            )
            return
        try:
            seeded = seed_event_ping_roles(self._settings_store, guild)
        except SQLAlchemyError as exc:
            LOGGER.error(
                "Could not seed /settings roles event_ping; retrying on the "
                "next connection; error_type=%s",
                type(exc).__name__,
            )
            return
        if not seeded:
            return
        try:
            await self.apply_settings_change({"event_ping_role_ids"})
        except Exception as exc:
            # As broad as /settings' own apply: the value is stored either way
            # and is picked up by the next change or restart, so a failure here
            # must not stop the rest of the ready handler.
            LOGGER.error(
                "Could not apply the seeded event ping roles; they take effect "
                "on the next settings change or restart; error_type=%s",
                type(exc).__name__,
            )

    async def _announce_legacy_variables(self) -> None:
        """Tell the notification channel about variables /settings replaced.

        Posted once per startup rather than on every poll: it is a migration
        notice, and repeating it would bury the messages the channel exists
        for. The console warning stands whether or not this is delivered.
        """
        if self._legacy_variables_announced:
            return
        self._legacy_variables_announced = True
        present = legacy_variables_present(os.environ)
        if not present:
            LOGGER.debug("No legacy configuration warning to deliver")
            return
        delivered = await notifications.send_legacy_configuration_warning(
            self,
            present,
        )
        LOGGER.debug(
            "Legacy configuration warning delivery finished; variables=%s "
            "delivered=%s",
            len(present),
            delivered,
        )

    def _startup_status(self) -> str:
        """Describe only the schedules that this configuration actually runs."""
        gw2_api_enabled = self._config.gw2_api_enabled
        reporting_enabled = gw2_api_enabled and self._config.notifications_enabled
        schedules: list[str] = []
        if gw2_api_enabled:
            schedules.append(
                "Storage polling every "
                f"{self._config.poll_interval_seconds} seconds"
            )
            schedules.append(
                "guild log polling every "
                f"{self._config.guild_log_poll_interval_seconds} seconds"
            )
        if reporting_enabled:
            schedules.append("overdue Trial member reporting daily at 17:00 UTC")
        schedules.append("raffle contribution reporting every 6 hours UTC")
        if reporting_enabled:
            schedules.append("guild member count topic updates every 60 seconds")
        status = "; ".join(schedules) + "."
        return status[0].upper() + status[1:]

    async def on_message(self, message: discord.Message) -> None:
        author_is_bot = bool(getattr(message.author, "bot", False))
        content = message.content.strip()
        diag_candidate = content.casefold() == "diag"
        notification_channel_id = self._config.discord_notification_channel_id
        channel_matches = notification_channel_id is not None and (
            getattr(message.channel, "id", None) == notification_channel_id
        )
        LOGGER.debug(
            "Discord message received; author_is_bot=%s notification_channel=%s "
            "characters=%s diag_candidate=%s",
            author_is_bot,
            channel_matches,
            len(message.content),
            diag_candidate,
        )
        if author_is_bot:
            LOGGER.debug("Ignoring Discord message from bot author")
            return
        if not diag_candidate:
            LOGGER.debug("Ignoring Discord message that is not a diag request")
            return
        if not channel_matches:
            LOGGER.debug("Ignoring diag request outside notification channel")
            return
        LOGGER.debug("Starting automated message diagnostics request")
        try:
            await self._send_automated_message_diagnostics(message.channel)
        except Exception as exc:
            LOGGER.error(
                "Automated message diagnostics request failed; error_type=%s",
                type(exc).__name__,
            )
            return
        LOGGER.debug("Automated message diagnostics request completed")

    async def on_thread_create(self, thread: discord.Thread) -> None:
        await self._apply_trial_forum_in_review_tag(thread)

    async def _apply_trial_forum_in_review_tag(
        self,
        thread: discord.Thread,
    ) -> None:
        await apply_trial_forum_in_review_tag(self, thread)

    async def _resolve_trial_forum_tags(
        self,
        thread: discord.Thread,
        tag_ids: set[int],
    ) -> dict[int, discord.ForumTag]:
        return await resolve_trial_forum_tags(self, thread, tag_ids)

    async def _send_automated_message_diagnostics(
        self,
        channel: Any,
        now: datetime | None = None,
    ) -> None:
        await notifications.send_automated_message_diagnostics(self, channel, now)

    async def authorize_raffle_command(
        self,
        interaction: discord.Interaction,
        required_role_id: int,
    ) -> bool:
        return await require_role(
            interaction,
            required_role_id,
            action="raffle command",
            denial="You do not have the required role for this raffle command.",
        )

    async def send_notification(
        self,
        message: str,
        embeds: Sequence[discord.Embed] = (),
    ) -> bool:
        return await self._try_send_notification(message, embeds)

    async def relay_commander_application(self, link: str) -> bool:
        """Announce a submitted commander application; see applications."""
        return await relay_commander_application(self, link)

    async def resolve_guild_member(
        self,
        username: str,
        *,
        force_refresh: bool = False,
    ) -> str | None:
        if self._guild_members is None:
            raise RuntimeError("Guild member cache was not initialized")
        resolved = await self._guild_members.resolve(
            username,
            force_refresh=force_refresh,
        )
        LOGGER.debug("Guild member resolution completed; matched=%s", resolved is not None)
        return resolved

    async def search_guild_members(
        self,
        query: str,
        *,
        limit: int = 25,
    ) -> list[str]:
        if self._guild_members is None:
            raise RuntimeError("Guild member cache was not initialized")
        results = await self._guild_members.search(query, limit=limit)
        LOGGER.debug("Guild member search completed; results=%s", len(results))
        return results

    async def search_track_candidates(
        self,
        query: str,
        *,
        limit: int = 25,
    ) -> list[str]:
        """Guild members /track can act on: past the 14-day mark, or tracked."""
        if self._guild_members is None:
            raise RuntimeError("Guild member cache was not initialized")
        results = await self._guild_members.search(
            query,
            limit=limit,
            overdue_trials_at=datetime.now(UTC),
            also_include=self.get_tracked_trial_members(),
        )
        LOGGER.debug(
            "Track candidate search completed; results=%s",
            len(results),
        )
        return results

    async def is_overdue_trial_member(self, username: str) -> bool:
        if self._guild_members is None:
            raise RuntimeError("Guild member cache was not initialized")
        return await self._guild_members.is_overdue_trial(
            username,
            datetime.now(UTC),
        )

    def get_tracked_trial_members(self) -> set[str]:
        return self._raffle_store.get_tracked_trial_members()

    def get_tracked_trial_member_times(self) -> dict[str, datetime]:
        return self._raffle_store.get_tracked_trial_member_times()

    def is_trial_member_tracked(self, username: str) -> bool:
        return self._raffle_store.is_trial_member_tracked(username)

    def toggle_trial_member_tracking(
        self,
        username: str,
        discord_user_id: int,
    ) -> bool:
        return self._raffle_store.toggle_trial_member_tracking(
            username,
            discord_user_id,
        )

    def untrack_trial_member(self, username: str) -> None:
        self._raffle_store.untrack_trial_member(username)

    def add_manual_raffle_ticket(
        self,
        username: str,
    ) -> RaffleTotal:
        return self._raffle_store.add_manual_ticket(
            username,
            excluded_usernames=self._config.raffle_excluded_accounts,
        )

    async def add_officer_raffle_purchase(
        self,
        username: str,
        amount: int,
    ) -> RaffleTotal:
        total = self._raffle_store.add_officer_purchase(
            username,
            amount,
            excluded_usernames=self._config.raffle_excluded_accounts,
        )
        LOGGER.debug(
            "Delivering officer raffle purchase notifications; amount=%s",
            amount,
        )
        await self._send_pending_raffle_notifications()
        await self._send_pending_deposit_audit_notifications()
        await self._send_pending_raffle_milestones()
        LOGGER.debug(
            "Officer raffle purchase notification attempts completed; amount=%s",
            amount,
        )
        return total

    def remove_gold_raffle_tickets(
        self,
        username: str,
        amount: int = 1,
    ) -> RaffleTotal:
        return self._raffle_store.remove_gold_tickets(username, amount)

    def get_raffle_total(self, username: str) -> RaffleTotal:
        return self._raffle_store.get_total(username)

    def get_raffle_totals(self) -> list[RaffleTotal]:
        return self._raffle_store.get_totals()

    def get_raffle_contributions(
        self,
        start: datetime,
        end: datetime,
    ) -> list[RaffleContribution]:
        return self._raffle_store.get_contributions(start, end)

    def get_lifetime_raffle_contributions(self) -> list[RaffleContribution]:
        return self._raffle_store.get_lifetime_contributions()

    def get_linked_raffle_username(self, discord_user_id: int) -> str | None:
        return self._raffle_store.get_linked_username(discord_user_id)

    def link_raffle_account(self, discord_user_id: int, username: str) -> None:
        self._raffle_store.link_account(discord_user_id, username)

    def run_raffle(self) -> RaffleResult | None:
        return self._raffle_store.run_raffle()

    def get_pending_raffle_result(self) -> RaffleResult | None:
        return self._raffle_store.get_pending_raffle_result()

    def get_raffle_audit(self, run_id: int) -> RaffleAudit | None:
        return self._raffle_store.get_raffle_audit(run_id)

    def get_raffle_run_summaries(self) -> list[RaffleRunSummary]:
        return self._raffle_store.get_raffle_run_summaries()

    def mark_raffle_announcement_sent(self, run_id: int) -> None:
        self._raffle_store.mark_raffle_announcement_sent(run_id)

    async def refresh_guild_log(self) -> bool:
        return await guild_log.refresh_guild_log(self)

    async def _sync_commands(self) -> None:
        guild_id = self._config.discord_command_guild_id
        LOGGER.debug("Synchronizing application commands for guild %s", guild_id)
        guild = discord.Object(id=guild_id)
        self.tree.copy_global_to(guild=guild)
        try:
            commands = await self.tree.sync(guild=guild)
        except discord.Forbidden as exc:
            if exc.code != 50001:
                raise
            LOGGER.error(
                "Could not register application commands in Discord guild %s: "
                "Missing Access. Verify DISCORD_COMMAND_GUILD_ID and install the "
                "application in that server with the bot and "
                "applications.commands scopes. Monitoring will continue without "
                "slash commands.",
                guild_id,
            )
            return
        self.tree.clear_commands(guild=None)
        await self.tree.sync()
        LOGGER.info(
            "Synced %s application commands to Discord guild %s and cleared globals",
            len(commands),
            guild_id,
        )

    async def _poll_guild_stash(self) -> None:
        await guild_stash.poll_guild_stash(self)

    async def _record_guild_stash_balance(self) -> int:
        return await guild_stash.record_guild_stash_balance(self)

    async def _poll_guild_storage(self) -> None:
        await guild_storage.poll_guild_storage(self)

    async def _handle_storage(self, storage: list[dict[str, Any]]) -> None:
        await guild_storage.handle_storage(self, storage)

    async def _try_send_feast_notification(self, message: str) -> bool:
        return await guild_storage.try_send_feast_notification(self, message)

    async def _send_feast_private_message(self, message: str) -> None:
        await guild_storage.send_feast_private_message(self, message)

    async def _poll_overdue_trials(self) -> None:
        await poll_overdue_trials(self)

    async def _build_trial_report_messages(
        self,
        now: datetime | None = None,
    ) -> list[str]:
        return await build_trial_report_messages(self, now)

    async def _check_overdue_trials(self, now: datetime | None = None) -> bool:
        return await check_overdue_trials(self, now)

    def _create_check_command(self) -> app_commands.Command[Any, ..., None]:
        return create_check_command(self)

    async def _handle_check_command(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await handle_check_command(self, interaction)

    def _create_track_command(self) -> app_commands.Command[Any, ..., None]:
        return create_track_command(self)

    async def _track_member_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await track_member_autocomplete(self, interaction, current)

    async def _handle_track_command(
        self,
        interaction: discord.Interaction,
        username: str,
    ) -> None:
        await handle_track_command(self, interaction, username)

    def _create_pending_command(self) -> app_commands.Command[Any, ..., None]:
        return create_pending_command(self)

    async def _handle_pending_command(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await handle_pending_command(self, interaction)

    async def _build_pending_invite_messages(self) -> list[str]:
        return await build_pending_invite_messages(self)

    async def build_pending_invite_entries(self) -> PendingInvites:
        """The pending in-game invites, matched to Discord where possible.

        Public because the roster page's "Pending invites" section is built
        from the same list the /pending command reports.
        """
        return await build_pending_invite_entries(self)
    @property
    def event_store(self) -> EventStore:
        return self._event_store

    @property
    def raffle_store(self) -> RaffleStore:
        return self._raffle_store

    @property
    def poll_store(self) -> PollStore:
        return self._poll_store

    @property
    def event_timezone(self) -> ZoneInfo:
        return self._event_timezone

    async def _poll_event_updates(self) -> None:
        await event_scheduler.poll_event_updates(self)

    async def _poll_scheduled_poll_closings(self) -> None:
        await poll_closing.poll_scheduled_closings(self)

    async def _poll_guild_member_count_topic(self) -> None:
        await member_count.poll_guild_member_count_topic(self)

    async def _update_guild_member_count_topic(self) -> bool:
        return await member_count.update_guild_member_count_topic(self)

    async def _try_update_logging_channel_topic(self, topic: str) -> bool:
        return await member_count.try_update_logging_channel_topic(self, topic)

    async def _poll_raffle_contributions(self) -> None:
        await raffle_reports.poll_raffle_contributions(self)

    async def _poll_profit_sync(self) -> None:
        """Read every member's Trading Post data once a day, in the background.

        A dashboard opened between passes reads the database instead of the
        GW2 API. The page's Load button still forces a live read for a member
        who wants the last few minutes as well.
        """
        # Nothing is waiting on this, and a restart should not have every
        # member's history re-read before the bot has finished connecting.
        await asyncio.sleep(PROFIT_SYNC_STARTUP_DELAY_SECONDS)
        while not self.is_closed():
            service = self.profit_service
            if service is None:
                LOGGER.debug(
                    "Skipped the Trading Post sync; service=unavailable"
                )
            else:
                try:
                    await service.warm_item_facts()
                    await service.sync_all_members()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # A background pass must survive anything one member's
                    # data can do to it, or the daily sync stops for everyone.
                    LOGGER.exception(
                        "The Trading Post sync pass failed; error_type=%s",
                        type(exc).__name__,
                    )
            await asyncio.sleep(PROFIT_SYNC_INTERVAL_SECONDS)

    async def _send_raffle_contribution_report(self, report_end: datetime) -> None:
        await raffle_reports.send_raffle_contribution_report(self, report_end)

    async def _send_raffle_contribution_message(self, message: str) -> None:
        await raffle_reports.send_raffle_contribution_message(self, message)

    async def _send_raffle_contribution_embed(
        self,
        embed: discord.Embed,
        view: discord.ui.View | None,
    ) -> None:
        await raffle_reports.send_raffle_contribution_embed(self, embed, view)

    async def _get_raffle_contribution_channel(self) -> Any:
        return await raffle_reports.get_raffle_contribution_channel(self)

    async def _resolve_trial_member_discord_statuses(
        self,
        usernames: list[str],
    ) -> list[TrialMemberReportEntry]:
        return await resolve_trial_member_discord_statuses(self, usernames)

    async def _resolve_trial_forum_matches(
        self,
        usernames: list[str],
        *,
        resolve_status: bool = True,
    ) -> TrialForumMatches:
        return await resolve_trial_forum_matches(
            self, usernames, resolve_status=resolve_status
        )

    async def _refresh_trial_forum_index(
        self,
        forum: discord.ForumChannel,
    ) -> bool:
        return await refresh_trial_forum_index(self, forum)

    async def _poll_guild_log(self) -> None:
        await guild_log.poll_guild_log(self)

    async def _send_pending_raffle_notifications(self) -> None:
        await guild_log.send_pending_raffle_notifications(self)

    async def _send_pending_gold_withdrawal_notifications(self) -> None:
        await guild_log.send_pending_gold_withdrawal_notifications(self)

    async def _send_pending_deposit_audit_notifications(self) -> None:
        await guild_log.send_pending_deposit_audit_notifications(self)

    async def _send_pending_raffle_milestones(self) -> None:
        await guild_log.send_pending_raffle_milestones(self)

    async def _send_pending_leave_notifications(self) -> None:
        await guild_log.send_pending_leave_notifications(self)

    async def _send_pending_join_notifications(self) -> None:
        await guild_log.send_pending_join_notifications(self)

    async def _send_pending_invite_notifications(self) -> None:
        await guild_log.send_pending_invite_notifications(self)

    async def _send_pending_rank_change_notifications(self) -> None:
        await guild_log.send_pending_rank_change_notifications(self)

    async def _try_send_notification(
        self,
        message: str,
        embeds: Sequence[discord.Embed] = (),
    ) -> bool:
        return await notifications.try_send_notification(self, message, embeds)

    async def _try_send_raffle_contribution_message(self, message: str) -> bool:
        return await raffle_reports.try_send_raffle_contribution_message(self, message)

    async def _try_send_raffle_contribution_embed(
        self,
        embed: discord.Embed,
    ) -> bool:
        return await raffle_reports.try_send_raffle_contribution_embed(self, embed)

    async def _send_notification(
        self,
        message: str,
        embeds: Sequence[discord.Embed] = (),
    ) -> None:
        await notifications.send_notification(self, message, embeds)

    async def _get_notification_channel(self) -> Any:
        return await notifications.get_notification_channel(self)
