from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Awaitable, Callable, Literal
from urllib.parse import urlencode

import aiohttp
import discord
from aiohttp import web
from sqlalchemy.exc import SQLAlchemyError

from gw2bot.config import Config
from gw2bot.core.dashboard_ranges import (
    CUSTOM_RANGE,
    DEFAULT_RANGE,
    EVENTS_DASHBOARD,
    FOOD_DASHBOARD,
    GOLD_DASHBOARD,
    ROSTER_DASHBOARD,
    StoredRange,
    is_servable,
)
from gw2bot.core.discord_utils import (
    discord_failure_signature,
    resolve_display_name,
    user_has_role,
)
from gw2bot.events.stats import (
    EVENT_STATS_RANGES,
    EventRunGroup,
    EventStats,
    build_event_stats,
)
from gw2bot.gw2.feast_stock import (
    FEAST_USAGE_RANGES,
    MAX_FEAST_COST_COPPER,
    TRACKED_FEASTS,
    Feast,
    FeastAddition,
    FeastDayPoint,
    FeastRestock,
    FeastStockSeries,
    depositors_for_addition,
    feast_additions,
    feast_consumptions,
    feast_day_series,
    feast_removals,
    window_series,
)
from gw2bot.gold import GOLD_RANGES, GoldEvent, build_gold_series
from gw2bot.profit.api import ProfitApiError
from gw2bot.profit.models import (
    DEFAULT_TRADE_SORT,
    PRESET_REPORT_RANGES,
    TRADE_SORT_KEYS,
    ReportWindow,
)
from gw2bot.profit.store import MAX_REPORT_DAYS, MIN_REPORT_DAYS
from gw2bot.profit.service import (
    MissingProfitApiKey,
    serialize_delivery,
    serialize_open_orders,
    serialize_profit_report,
    serialize_trades,
)

from gw2bot.roster import ROSTER_RANGES, RosterEvent, build_roster_series
from gw2bot.settings.definitions import MAX_EVENT_PING_ROLES
from gw2bot.version import __version__
from gw2bot.web import auth
from gw2bot.web.calendar import (
    LIST_HORIZON,
    LIST_MAX_ENTRIES,
    CalendarEntry,
    EntryFilter,
    ListCursor,
    calendar_entries,
    event_list_page,
    ping_group_label,
)
from gw2bot.web.pages import (
    CALENDAR_PAGE,
    EVENTS_OFFICER_ONLY_PAGE,
    EVENTS_PAGE,
    FOOD_PAGE,
    GOLD_OFFICER_ONLY_PAGE,
    GOLD_PAGE,
    LOGIN_FAILED_PAGE,
    MEMBERS_ONLY_PAGE,
    OFFICER_ONLY_PAGE,
    ROSTER_OFFICER_ONLY_PAGE,
    ROSTER_PAGE,
    SERVICE_UNAVAILABLE_PAGE,
    SIGNED_OUT_PAGE,
    sign_in_page,
)
from gw2bot.web.pages.profit import (
    PAGE_SIZE_DEFAULT,
    PAGE_SIZE_LIMIT,
    PROFIT_PAGE,
)

if TYPE_CHECKING:
    from gw2bot.bot import Gw2Bot

LOGGER = logging.getLogger(__name__)

_PROFIT_READ_ERRORS = (
    MissingProfitApiKey,
    aiohttp.ClientError,
    TimeoutError,
    ProfitApiError,
    SQLAlchemyError,
    ValueError,
)

MAX_RANGE_DAYS = 62
NAME_CACHE_TTL_SECONDS = 3600

# The longest custom window the history dashboards will serve. A hand-typed
# range is otherwise unbounded, and every row between its edges is read into
# memory before anything is drawn. The profit report is bounded by how long
# the bot has been collecting for that member instead.
MAX_CUSTOM_WINDOW_SECONDS = 366 * 24 * 60 * 60

# A session cookie only proves the holder was a guild member when they signed
# in, so membership is re-checked on later requests too. The cache keeps that
# off Discord's API on every request while bounding how long a departed or
# banned member keeps access.
MEMBERSHIP_CACHE_TTL_SECONDS = 300

# How long a stale membership answer keeps being served while Discord cannot be
# reached. Without it an outage turns every request into another fetch_member
# call against a rate-limited endpoint, because the failed lookup never re-arms
# the cache entry.
MEMBERSHIP_FAILURE_BACKOFF_SECONDS = 60

UNKNOWN_NAME = "Unknown"

# The longest search the matched trade list accepts. Item names run to about
# seventy characters, so anything longer can only match nothing.
MAX_TRADE_SEARCH_LENGTH = 100

# The longest transaction id a trade can be hidden by. GW2 sends a number;
# one it ever sent without one is stored as a 64-character digest.
MAX_TRANSACTION_ID_LENGTH = 128

# How long one build of the pending-invite list is served to the roster page.
# Building it costs a GW2 API call and a refresh of the Trial application forum
# index, and an invite that has not been accepted yet changes far more slowly
# than a page is reloaded, so the list is cached rather than rebuilt per
# request.
PENDING_INVITE_CACHE_TTL_SECONDS = 300

# How long one read of who holds the role /event new needs is served to the
# events page. Reading it walks the server's whole member list, a request per
# thousand members, and commanders are appointed far less often than the page
# is reloaded.
COMMANDER_ROSTER_CACHE_TTL_SECONDS = 300

# The most members Discord's member list answers with in one request.
MEMBER_LIST_PAGE_SIZE = 1000

# Where the feast dashboard's replay of the shelf starts: the epoch, so the
# read covers every count ever recorded and the first of them opens the queue
# of lots the daily costs are drawn from.
FEAST_HISTORY_ORIGIN = 0.0

# The feast usage dashboard is gated behind the role /settings roles food_page
# names, which follows /raffle removetickets' role until it is set apart, the
# roster history behind /settings roles roster_page, the guild bank's gold
# history behind /settings roles gold_page, and the event statistics behind
# /settings roles events_page; those three start from the same role.

# Where the role-gated dashboards answered before they moved under /admin.
# Each is only a redirect to its new address, kept for the bookmarks that
# still point at it, and carries nothing about a member - the page it sends
# the reader to asks for the sign-in and the role itself.
LEGACY_DASHBOARD_PATHS: Mapping[str, str] = {
    "/food": "/admin/food",
    "/roster": "/admin/roster",
    "/gold": "/admin/gold",
}

# Every response this server sends is scoped to one signed-in member, so none
# of it may be kept by the reverse proxy the README asks operators to run, by a
# shared cache, or by the browser's back/forward cache.
NO_STORE = "no-store, private"

# Paths reachable without a session; everything else is members-only. The
# site root is public because it holds nothing: it only redirects to
# /calendar, which asks for the sign-in itself. The old dashboard addresses
# are public for the same reason.
PUBLIC_PATHS = frozenset(
    {"/", "/login", "/oauth/callback", "/logout", "/favicon.ico"}
) | frozenset(LEGACY_DASHBOARD_PATHS)

_Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

# Request mappings accept string keys. aiohttp 3.13 removed the RequestKey
# helper that used to add generic typing around this entry.
SESSION_KEY = "web_session"


@dataclass(frozen=True, slots=True)
class _Window:
    """The stretch of history one dashboard request asks to be drawn.

    ``key`` is echoed back to the page as the range it got, which is the
    preset's own name or ``CUSTOM_RANGE``. ``remembered`` says the window came
    from the member's stored choice rather than from the request, which is
    what lets the page mark the button it was given rather than the one it
    asked for.

    ``picked_until`` is the far edge the reader asked for before it was cut
    back to the present, which is the edge their choice is remembered by: a
    window ending today is being asked for the whole of today, and freezing
    it at the moment they pressed Apply would leave the rest of the day out
    of every later visit.
    """

    key: str
    since: float
    until: float
    remembered: bool = False
    picked_until: float | None = None


@dataclass(frozen=True, slots=True)
class _TradeQuery:
    """The page of matched trades one request asks for, and in what order."""

    page: int
    size: int
    sort: str
    descending: bool
    search: str


def _redirect(location: str) -> web.Response:
    return web.Response(
        status=302,
        headers={"Location": location, "Cache-Control": NO_STORE},
    )


class WebServer:
    def __init__(
        self,
        bot: Gw2Bot,
        config: Config,
        http: aiohttp.ClientSession,
    ):
        if (
            config.web_base_url is None
            or config.discord_oauth_client_id is None
            or config.discord_oauth_client_secret is None
            or config.web_session_secret is None
        ):
            raise ValueError(
                "WebServer requires the web configuration values"
            )
        self._bot = bot
        self._config = config
        self._http = http
        self._base_url = config.web_base_url
        self._client_id = config.discord_oauth_client_id
        self._client_secret = config.discord_oauth_client_secret
        self._session_secret = config.web_session_secret
        self._session_ttl = config.web_session_ttl_seconds
        self._redirect_uri = f"{config.web_base_url}/oauth/callback"
        self._secure_cookies = config.web_base_url.startswith("https://")
        self._runner: web.AppRunner | None = None
        self._names: dict[int, tuple[str, float]] = {}
        # user id -> (is_member, monotonic time the answer stops being trusted)
        self._members: dict[int, tuple[bool, float]] = {}
        # (role id, user id) -> (holds the role, monotonic expiry). Cached
        # with the same TTL and outage backoff as _members. Keyed by the role
        # as well as the user because three pages are gated by three settings,
        # and an operator may point them at different roles.
        self._role_members: dict[tuple[int, int], tuple[bool, float]] = {}
        # Who held the event-creation role at the last read, id to display
        # name (None when Discord would not list the members), and the
        # monotonic time that answer stops being served. None until read.
        self._commanders: tuple[dict[int, str] | None, float] | None = None
        # The last built pending-invite payload and the monotonic time it
        # stops being served, or None while none has been built.
        self._pending_invites: tuple[list[dict[str, object]], float] | None = (
            None
        )
        self.app = web.Application(
            middlewares=[self._log_middleware, self._auth_middleware]
        )
        self.app.add_routes(
            [
                web.get("/", self._index),
                web.get("/calendar", self._calendar),
                web.get("/login", self._login),
                web.get("/oauth/callback", self._callback),
                # POST, not GET: a GET sign-out is a CSRF any third-party page
                # could fire with an <img> tag. SameSite=Lax withholds the
                # session cookie from a cross-site POST, so this cannot be
                # triggered from off-site.
                web.post("/logout", self._logout),
                web.get("/api/me", self._me),
                web.get("/healthz", self._healthz),
                web.get("/api/events", self._events),
                web.get("/api/events/list", self._event_list),
                web.get("/admin/food", self._food),
                web.get("/api/food", self._food_data),
                # POST, not GET: it writes what a restock cost, and the
                # SameSite=Lax session cookie is withheld from a cross-site
                # POST, so no third-party page can fire it.
                web.post("/api/food/cost", self._food_cost),
                web.get("/admin/roster", self._roster),
                web.get("/api/roster", self._roster_data),
                web.get("/api/pending", self._pending_data),
                web.get("/admin/gold", self._gold),
                web.get("/api/gold", self._gold_data),
                web.get("/admin/events", self._event_stats),
                # Under /api/admin rather than beside the others because
                # /api/events is already the calendar's.
                web.get("/api/admin/events", self._event_stats_data),
                web.get("/profit", self._profit),
                web.get("/api/profit", self._profit_data),
                # Delivery and open orders are served apart from the realized
                # report so the page can draw each section the moment its own
                # data lands, rather than holding all three behind the
                # slowest.
                web.get("/api/profit/delivery", self._profit_delivery),
                web.get("/api/profit/orders", self._profit_orders),
                # Asked for once the realized report has landed, because it
                # reads the matches that report's load brings up to date.
                web.get("/api/profit/trades", self._profit_trades),
                # POST, not GET: it changes stored member state, and the
                # SameSite=Lax session cookie is withheld from a cross-site
                # POST, so no third-party page can fire it.
                web.post(
                    "/api/profit/exclusions",
                    self._profit_exclusion,
                ),
                web.post(
                    "/api/profit/item-exclusions",
                    self._profit_item_exclusion,
                ),
                web.post(
                    "/api/profit/trade-exclusions",
                    self._profit_trade_exclusion,
                ),
                *(
                    web.get(path, self._legacy_dashboard)
                    for path in LEGACY_DASHBOARD_PATHS
                ),
            ]
        )

    async def start(self) -> None:
        # aiohttp's built-in access log prints full request targets with
        # query strings, which would leak OAuth codes; the log middleware
        # records sanitized paths instead.
        runner = web.AppRunner(self.app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", self._config.web_port)
        try:
            await site.start()
        except OSError:
            # The port is taken or unusable. setup() already allocated the
            # runner's server infrastructure, and stop() keys off _runner, so
            # release it here or it leaks for the life of the process.
            await runner.cleanup()
            raise
        self._runner = runner
        LOGGER.info(
            "Web calendar server listening; port=%s",
            self._config.web_port,
        )

    async def stop(self) -> None:
        if self._runner is None:
            return
        await self._runner.cleanup()
        self._runner = None
        LOGGER.debug("Web calendar server stopped")

    @web.middleware
    async def _log_middleware(
        self,
        request: web.Request,
        handler: _Handler,
    ) -> web.StreamResponse:
        started = time.monotonic()
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            LOGGER.debug(
                "Web request; method=%s path=%s status=%s duration_ms=%s",
                request.method,
                request.path,
                exc.status,
                int((time.monotonic() - started) * 1000),
            )
            raise
        LOGGER.debug(
            "Web request; method=%s path=%s status=%s duration_ms=%s",
            request.method,
            request.path,
            response.status,
            int((time.monotonic() - started) * 1000),
        )
        return response

    @web.middleware
    async def _auth_middleware(
        self,
        request: web.Request,
        handler: _Handler,
    ) -> web.StreamResponse:
        if request.path in PUBLIC_PATHS:
            return await handler(request)
        cookie = request.cookies.get(auth.SESSION_COOKIE, "")
        session = auth.verify_session(
            self._session_secret,
            cookie,
            datetime.now(UTC),
        )
        if session is None:
            LOGGER.debug(
                "Rejected unauthenticated web request; path=%s",
                request.path,
            )
            if request.path.startswith("/api/"):
                return self._json({"error": "unauthorized"}, status=401)
            return_to = auth.sanitize_return_target(str(request.rel_url))
            login_url = f"/login?{urlencode({'next': return_to})}"
            LOGGER.debug(
                "Offering web sign-in; return_path=%s",
                return_to.partition("?")[0],
            )
            return self._html(sign_in_page(login_url), status=401)
        if await self._cached_membership(session.user_id) is False:
            LOGGER.info(
                "Revoked web session; signer is no longer a guild member; "
                "user_id=%s",
                session.user_id,
            )
            return self._members_only(request)
        request[SESSION_KEY] = session
        return await handler(request)

    def _members_only(self, request: web.Request) -> web.Response:
        if request.path.startswith("/api/"):
            response = self._json({"error": "forbidden"}, status=403)
        else:
            response = self._html(MEMBERS_ONLY_PAGE, status=403)
        response.del_cookie(auth.SESSION_COOKIE, path="/")
        return response

    @staticmethod
    def _html(document: str, status: int = 200) -> web.Response:
        return web.Response(
            text=document,
            status=status,
            content_type="text/html",
            headers={"Cache-Control": NO_STORE},
        )

    @staticmethod
    def _json(payload: dict[str, object], status: int = 200) -> web.Response:
        return web.json_response(
            payload,
            status=status,
            headers={"Cache-Control": NO_STORE},
        )

    def _profit_failure_response(
        self,
        user_id: int,
        error: Exception,
        *,
        scope: Literal["report", "section", "trades"],
        section: str | None = None,
    ) -> web.Response:
        """Map known profit failures without exposing their payloads."""
        context = "user_id=%s" if section is None else "user_id=%s section=%s"
        values = (user_id,) if section is None else (user_id, section)
        if isinstance(error, MissingProfitApiKey):
            LOGGER.debug(
                "Rejected profit %s; " + context + " reason=api-key-unset",
                scope, *values,
            )
            return self._json({"error": "api_key_missing"}, status=409)
        if isinstance(error, (aiohttp.ClientError, TimeoutError, ProfitApiError)):
            LOGGER.warning(
                "Could not serve profit %s; " + context + " error_type=%s",
                scope, *values, type(error).__name__,
            )
            return self._json({"error": "upstream unavailable"}, status=502)
        if isinstance(error, (SQLAlchemyError, ValueError)):
            LOGGER.error(
                "Could not build profit %s; " + context + " error_type=%s",
                scope, *values, type(error).__name__,
            )
            return self._json({"error": f"{scope} unavailable"}, status=500)
        raise error

    def _set_cookie(
        self,
        response: web.StreamResponse,
        name: str,
        value: str,
        max_age: int,
    ) -> None:
        response.set_cookie(
            name,
            value,
            max_age=max_age,
            path="/",
            httponly=True,
            samesite="Lax",
            secure=self._secure_cookies,
        )

    async def _index(self, request: web.Request) -> web.StreamResponse:
        # The calendar answers on /calendar, beside the other pages, so the
        # site can live on a path of the main domain rather than a subdomain
        # of its own. The root stays as this redirect for the bookmarks and
        # links that still point at it.
        return _redirect(auth.CALENDAR_PATH)

    async def _calendar(self, request: web.Request) -> web.StreamResponse:
        return self._html(CALENDAR_PAGE)

    async def _legacy_dashboard(
        self,
        request: web.Request,
    ) -> web.StreamResponse:
        # The role-gated dashboards answer under /admin now. The old address
        # sends the reader on rather than failing, the way the site root does
        # for the calendar.
        location = LEGACY_DASHBOARD_PATHS[request.path]
        LOGGER.debug(
            "Redirecting a moved dashboard; path=%s location=%s",
            request.path,
            location,
        )
        return _redirect(location)

    async def _login(self, request: web.Request) -> web.StreamResponse:
        return_to = auth.sanitize_return_target(request.query.get("next"))
        state, cookie = auth.sign_state(
            self._session_secret,
            datetime.now(UTC),
            return_to=return_to,
        )
        response = _redirect(
            auth.authorize_url(self._client_id, self._redirect_uri, state)
        )
        self._set_cookie(
            response,
            auth.STATE_COOKIE,
            cookie,
            auth.STATE_TTL_SECONDS,
        )
        LOGGER.debug(
            "Redirecting web login to Discord authorization; return_path=%s",
            return_to.partition("?")[0],
        )
        return response

    async def _callback(self, request: web.Request) -> web.StreamResponse:
        code = request.query.get("code", "")
        state = request.query.get("state", "")
        state_cookie = request.cookies.get(auth.STATE_COOKIE, "")
        now = datetime.now(UTC)
        error = request.query.get("error", "")
        if error:
            # Discord returned an error instead of a code. A silent
            # (prompt=none) attempt does this when it may not show a screen; a
            # one-time interactive retry resolves it.
            return self._retry_or_fail_authorization(
                error,
                state,
                state_cookie,
                now,
            )
        if not code or not auth.verify_state(
            self._session_secret,
            state_cookie,
            state,
            now,
        ):
            LOGGER.warning("OAuth state validation failed")
            response = self._html(LOGIN_FAILED_PAGE, status=403)
            response.del_cookie(auth.STATE_COOKIE, path="/")
            return response
        return_to = auth.state_return_target(
            self._session_secret,
            state_cookie,
        )
        try:
            token = await auth.exchange_code(
                self._http,
                self._client_id,
                self._client_secret,
                self._redirect_uri,
                code,
            )
            identity = await auth.fetch_identity(self._http, token)
        except auth.OAuthExchangeError:
            return self._html(SERVICE_UNAVAILABLE_PAGE, status=502)
        except aiohttp.ClientError as exc:
            LOGGER.warning(
                "OAuth exchange transport failure; error_type=%s",
                type(exc).__name__,
            )
            return self._html(SERVICE_UNAVAILABLE_PAGE, status=502)

        is_member = await self._check_guild_member(identity.user_id)
        if is_member is None:
            return self._html(SERVICE_UNAVAILABLE_PAGE, status=503)
        LOGGER.info(
            "Web login membership check; user_id=%s member=%s",
            identity.user_id,
            is_member,
        )
        if not is_member:
            response = self._html(MEMBERS_ONLY_PAGE, status=403)
            response.del_cookie(auth.STATE_COOKIE, path="/")
            return response

        session_value = auth.sign_session(
            self._session_secret,
            identity.user_id,
            identity.name,
            now + timedelta(seconds=self._session_ttl),
        )
        response = _redirect(return_to)
        self._set_cookie(
            response,
            auth.SESSION_COOKIE,
            session_value,
            self._session_ttl,
        )
        response.del_cookie(auth.STATE_COOKIE, path="/")
        LOGGER.debug(
            "Completed web login redirect; return_path=%s",
            return_to.partition("?")[0],
        )
        return response

    def _retry_or_fail_authorization(
        self,
        error: str,
        state: str,
        state_cookie: str,
        now: datetime,
    ) -> web.Response:
        safe_error = auth.sanitize_authorize_error(error)
        # Only retry an error a real prompt would resolve, only for a request
        # we actually started (the state cookie proves it and blocks a crafted
        # error from forcing a redirect), and only when this is not already the
        # retry, so a user is never bounced through consent more than once.
        promptable = error in auth.PROMPTABLE_AUTHORIZE_ERRORS
        valid_state = auth.verify_state(
            self._session_secret,
            state_cookie,
            state,
            now,
        )
        already_retried = auth.state_is_consent_retry(
            self._session_secret,
            state_cookie,
        )
        return_to = (
            auth.state_return_target(self._session_secret, state_cookie)
            if valid_state
            else "/"
        )
        if promptable and valid_state and not already_retried:
            LOGGER.info(
                "Silent Discord authorization needs a prompt; retrying with "
                "consent; error=%s",
                safe_error,
            )
            retry_state, cookie = auth.sign_state(
                self._session_secret,
                now,
                consent_retry=True,
                return_to=return_to,
            )
            response = _redirect(
                auth.authorize_url(
                    self._client_id,
                    self._redirect_uri,
                    retry_state,
                    prompt_none=False,
                )
            )
            self._set_cookie(
                response,
                auth.STATE_COOKIE,
                cookie,
                auth.STATE_TTL_SECONDS,
            )
            return response
        LOGGER.warning(
            "Discord authorization failed; error=%s promptable=%s "
            "valid_state=%s already_retried=%s",
            safe_error,
            promptable,
            valid_state,
            already_retried,
        )
        response = self._html(LOGIN_FAILED_PAGE, status=403)
        response.del_cookie(auth.STATE_COOKIE, path="/")
        return response

    async def _cached_membership(self, user_id: int) -> bool | None:
        """Membership for a signed-in user, cached for a short TTL."""
        cached = self._members.get(user_id)
        if cached is not None and time.monotonic() < cached[1]:
            return cached[0]
        membership = await self._check_guild_member(user_id)
        if membership is None:
            if cached is None:
                return None
            # Discord is unreachable. Fall back to the last known answer
            # rather than locking every signed-in member out of a calendar
            # that is read-only anyway; an unknown state is not evidence the
            # user left. Re-arm the entry for a short backoff so the outage
            # costs one lookup per window instead of one per request: the bot
            # runs without the members intent, so every check that misses the
            # cache is a fetch_member call against a rate-limited endpoint.
            self._members[user_id] = (
                cached[0],
                time.monotonic() + MEMBERSHIP_FAILURE_BACKOFF_SECONDS,
            )
            return cached[0]
        return membership

    async def _check_guild_member(self, user_id: int) -> bool | None:
        """Return membership, or None when Discord cannot be checked."""
        membership = await self._is_guild_member(user_id)
        if membership is not None:
            self._members[user_id] = (
                membership,
                time.monotonic() + MEMBERSHIP_CACHE_TTL_SECONDS,
            )
        return membership

    async def _is_guild_member(self, user_id: int) -> bool | None:
        guild = self._bot.get_guild(self._config.discord_command_guild_id)
        if guild is None:
            LOGGER.warning(
                "Membership check skipped; guild unavailable"
            )
            return None
        if guild.get_member(user_id) is not None:
            return True
        try:
            await guild.fetch_member(user_id)
        except discord.NotFound:
            return False
        except discord.HTTPException as exc:
            LOGGER.warning(
                "Membership check failed; error_type=%s",
                type(exc).__name__,
            )
            return None
        return True

    async def _cached_role(self, user_id: int, role_id: int) -> bool | None:
        """Whether a signed-in user holds a gated role, cached for a TTL."""
        key = (role_id, user_id)
        cached = self._role_members.get(key)
        if cached is not None and time.monotonic() < cached[1]:
            return cached[0]
        has_role = await self._check_role(user_id, role_id)
        if has_role is None:
            if cached is None:
                return None
            # Discord is unreachable. Ride the last known answer rather than
            # bouncing an officer off the page, and re-arm the entry for a
            # short backoff so the outage costs one lookup per window instead
            # of one per request (the bot runs without the members intent, so
            # every cache miss is a rate-limited fetch_member call).
            self._role_members[key] = (
                cached[0],
                time.monotonic() + MEMBERSHIP_FAILURE_BACKOFF_SECONDS,
            )
            return cached[0]
        return has_role

    async def _check_role(self, user_id: int, role_id: int) -> bool | None:
        """Return role membership, or None when Discord cannot be checked."""
        has_role = await self._member_holds_role(user_id, role_id)
        if has_role is not None:
            self._role_members[(role_id, user_id)] = (
                has_role,
                time.monotonic() + MEMBERSHIP_CACHE_TTL_SECONDS,
            )
        return has_role

    async def _member_holds_role(
        self,
        user_id: int,
        role_id: int,
    ) -> bool | None:
        """Whether the member holds ``role_id``, or None when unreachable."""
        guild = self._bot.get_guild(self._config.discord_command_guild_id)
        if guild is None:
            LOGGER.warning("Role check skipped; guild unavailable")
            return None
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return False
            except discord.HTTPException as exc:
                LOGGER.warning(
                    "Role check failed; error_type=%s",
                    type(exc).__name__,
                )
                return None
        return user_has_role(member, role_id)

    async def _require_role_access(
        self,
        request: web.Request,
        role_id: int,
        denial_page: str,
        feature: str,
    ) -> web.Response | None:
        """Return a denial response, or None when the caller may proceed.

        The auth middleware has already proven a valid session and current
        guild membership; this only adds the role check the gated pages need
        on top. ``feature`` names the page in the log line, so a refusal can
        be traced to the page that made it.
        """
        session = request[SESSION_KEY]
        authorized = await self._cached_role(session.user_id, role_id)
        if authorized is None:
            LOGGER.info(
                "Page authorization unavailable; Discord unreachable; "
                "page=%s user_id=%s",
                feature,
                session.user_id,
            )
            if request.path.startswith("/api/"):
                return self._json({"error": "unavailable"}, status=503)
            return self._html(SERVICE_UNAVAILABLE_PAGE, status=503)
        if not authorized:
            LOGGER.info(
                "Rejected page request; missing role; page=%s user_id=%s",
                feature,
                session.user_id,
            )
            if request.path.startswith("/api/"):
                return self._json({"error": "forbidden"}, status=403)
            return self._html(denial_page, status=403)
        return None

    async def _require_food_access(
        self,
        request: web.Request,
    ) -> web.Response | None:
        return await self._require_role_access(
            request,
            self._config.food_page_role_id,
            OFFICER_ONLY_PAGE,
            "food",
        )

    async def _require_roster_access(
        self,
        request: web.Request,
    ) -> web.Response | None:
        return await self._require_role_access(
            request,
            self._config.roster_page_role_id,
            ROSTER_OFFICER_ONLY_PAGE,
            "roster",
        )

    async def _require_gold_access(
        self,
        request: web.Request,
    ) -> web.Response | None:
        return await self._require_role_access(
            request,
            self._config.gold_page_role_id,
            GOLD_OFFICER_ONLY_PAGE,
            "gold",
        )

    async def _require_events_access(
        self,
        request: web.Request,
    ) -> web.Response | None:
        return await self._require_role_access(
            request,
            self._config.events_page_role_id,
            EVENTS_OFFICER_ONLY_PAGE,
            "events",
        )

    async def _logout(self, request: web.Request) -> web.StreamResponse:
        response = self._html(SIGNED_OUT_PAGE)
        response.del_cookie(auth.SESSION_COOKIE, path="/")
        LOGGER.debug("Cleared web session cookie on logout")
        return response

    async def _me(self, request: web.Request) -> web.StreamResponse:
        session = request[SESSION_KEY]
        return self._json({"name": session.name})

    async def _healthz(self, request: web.Request) -> web.StreamResponse:
        # Any signed-in member may ask, with no role behind it. Answering at
        # all is the health: it reads neither the database nor Discord, and
        # the version was read from its stamp once at import.
        return self._json({"status": "ok", "version": __version__})

    async def _profit(self, request: web.Request) -> web.StreamResponse:
        LOGGER.debug("Serving profit dashboard page")
        return self._html(PROFIT_PAGE)

    async def _profit_data(self, request: web.Request) -> web.StreamResponse:
        # The window is optional. A page opened without one is served the
        # window the member last chose, so the dashboard reopens where they
        # left it instead of falling back to the 30-day default.
        requested = self._requested_report_window(request)
        if isinstance(requested, web.Response):
            return requested
        service = self._bot.profit_service
        if service is None:
            LOGGER.error("Could not serve profit report; service=unavailable")
            return self._json({"error": "unavailable"}, status=503)
        session = request[SESSION_KEY]
        try:
            resolved = await service.resolve_report_window(
                session.user_id,
                requested,
            )
            report = await service.load_report(
                session.user_id,
                resolved.window,
                force=self._forced(request),
            )
        except _PROFIT_READ_ERRORS as exc:
            return self._profit_failure_response(
                session.user_id, exc, scope="report"
            )
        payload = serialize_profit_report(report)
        payload["remembered_window"] = resolved.remembered
        LOGGER.debug(
            "Served profit report; user_id=%s days=%s range=%s "
            "remembered_window=%s realized_items=%s unrealized_items=%s",
            session.user_id,
            report.days,
            report.range_key,
            requested is None,
            len(report.realized.items),
            len(report.unrealized.items),
        )
        return self._json(payload)

    def _requested_report_window(
        self,
        request: web.Request,
    ) -> ReportWindow | web.Response | None:
        """The window a profit request names, or the refusal to serve it.

        ``None`` means the request named none at all, which is what a page
        opening on the member's remembered window sends. A ``range`` is one of
        the three preset buttons or a pair of picked dates; ``days`` is the
        rolling window a ``/profit view 60`` link carries, kept because a link
        already in a member's Discord history must keep working.
        """
        range_key = request.query.get("range")
        if range_key == CUSTOM_RANGE:
            return self._custom_report_window(request)
        if range_key is not None:
            preset = PRESET_REPORT_RANGES.get(range_key)
            if preset is None:
                LOGGER.debug("Rejected profit report; reason=range")
                return self._json({"error": "invalid range"}, status=400)
            return ReportWindow(days=preset)
        raw_days = request.query.get("days")
        if raw_days is None:
            return None
        try:
            days = int(raw_days)
        except ValueError:
            LOGGER.debug("Rejected profit report; reason=days-malformed")
            return self._json({"error": "invalid days"}, status=400)
        if not MIN_REPORT_DAYS <= days <= MAX_REPORT_DAYS:
            LOGGER.debug("Rejected profit report; reason=days-range")
            return self._json({"error": "invalid days"}, status=400)
        return ReportWindow(days=days)

    def _custom_report_window(
        self,
        request: web.Request,
    ) -> ReportWindow | web.Response:
        """The window a picked pair of dates asks the profit report for.

        Both bounds are whole seconds the page computed from the UTC dates the
        member picked, so the pair is read as integers and anything else is
        refused rather than coerced. The report is bounded by how long the bot
        has been collecting rather than by the year the other dashboards cap
        at, so the widest pair accepted here is the widest report there is.
        """
        try:
            since = int(request.query["start"])
            until = int(request.query["end"])
        except (KeyError, ValueError):
            LOGGER.debug("Rejected profit report; reason=custom-bounds")
            return self._json({"error": "invalid range"}, status=400)
        now = int(datetime.now(UTC).timestamp())
        # Nothing has been traded in a moment that has not happened, so a
        # window opening after the present is refused rather than drawn empty.
        # Nothing was traded before the epoch either, and both bounds become
        # datetimes below, so a number no calendar can hold is refused here
        # rather than raising its way out of the report.
        if since < 0 or until <= since or min(until, now) <= since:
            LOGGER.debug("Rejected profit report; reason=custom-order")
            return self._json({"error": "invalid range"}, status=400)
        if until - since > MAX_REPORT_DAYS * 86400:
            LOGGER.debug("Rejected profit report; reason=custom-span")
            return self._json({"error": "invalid range"}, status=400)
        window = ReportWindow.between(since, until)
        if not MIN_REPORT_DAYS <= window.days <= MAX_REPORT_DAYS:
            LOGGER.debug("Rejected profit report; reason=custom-span")
            return self._json({"error": "invalid range"}, status=400)
        LOGGER.debug(
            "Accepted a custom profit window; days=%s ended_early=%s",
            window.days,
            until > now,
        )
        return window

    @staticmethod
    def _forced(request: web.Request) -> bool:
        """Whether the reader asked for a refresh rather than a cached read."""
        return request.query.get("refresh") == "1"

    async def _profit_section(
        self,
        request: web.Request,
        section: str,
    ) -> web.StreamResponse:
        """Serve one independently loadable piece of the profit dashboard."""
        service = self._bot.profit_service
        if service is None:
            LOGGER.error(
                "Could not serve profit section; section=%s "
                "service=unavailable",
                section,
            )
            return self._json({"error": "unavailable"}, status=503)
        session = request[SESSION_KEY]
        try:
            if section == "delivery":
                payload = serialize_delivery(
                    await service.load_delivery(
                        session.user_id,
                        force=self._forced(request),
                    )
                )
            else:
                payload = serialize_open_orders(
                    await service.load_open_orders(
                        session.user_id,
                        force=self._forced(request),
                    )
                )
        except _PROFIT_READ_ERRORS as exc:
            return self._profit_failure_response(
                session.user_id, exc, scope="section", section=section
            )
        LOGGER.debug(
            "Served profit section; user_id=%s section=%s",
            session.user_id,
            section,
        )
        return self._json(payload)

    async def _profit_delivery(
        self,
        request: web.Request,
    ) -> web.StreamResponse:
        return await self._profit_section(request, "delivery")

    async def _profit_orders(
        self,
        request: web.Request,
    ) -> web.StreamResponse:
        return await self._profit_section(request, "orders")

    async def _profit_trades(
        self,
        request: web.Request,
    ) -> web.StreamResponse:
        """One page of the matched trades sold in the report on screen.

        The request names the instants that report was built between rather
        than the window it was asked for: **24h** is measured back from the
        moment it is read, so reading it again here would cut a different
        sale off its far end than the report did.
        """
        bounds = self._requested_trade_bounds(request)
        if isinstance(bounds, web.Response):
            return bounds
        query = self._requested_trade_query(request)
        if isinstance(query, web.Response):
            return query
        service = self._bot.profit_service
        if service is None:
            LOGGER.error("Could not serve profit trades; service=unavailable")
            return self._json({"error": "unavailable"}, status=503)
        session = request[SESSION_KEY]
        since, until = bounds
        try:
            report = await service.load_trades(
                session.user_id,
                since,
                until,
                page=query.page,
                size=query.size,
                sort=query.sort,
                descending=query.descending,
                search=query.search,
            )
        except _PROFIT_READ_ERRORS as exc:
            return self._profit_failure_response(
                session.user_id, exc, scope="trades"
            )
        LOGGER.debug(
            "Served profit trades; user_id=%s total=%s page=%s rows=%s "
            "hidden=%s",
            session.user_id,
            report.page.total,
            report.page.page,
            len(report.page.trades),
            len(report.hidden),
        )
        return self._json(serialize_trades(report))

    def _requested_trade_bounds(
        self,
        request: web.Request,
    ) -> tuple[datetime, datetime | None] | web.Response:
        """The instants a trade list request names, as the report gave them.

        ``since`` is the report's ``window.start`` and ``until`` its
        ``window.end``, sent only when the report says the window is closed.
        Both are whole epoch seconds and are refused rather than coerced; a
        bound past tomorrow is refused too, since no report names one and
        a big enough number is not a date at all.
        """
        try:
            since = int(request.query["since"])
            raw_until = request.query.get("until")
            until = None if raw_until is None else int(raw_until)
        except (KeyError, ValueError):
            LOGGER.debug("Rejected profit trades; reason=bounds-malformed")
            return self._json({"error": "invalid range"}, status=400)
        latest = int(datetime.now(UTC).timestamp()) + 86400
        if (
            not 0 <= since <= latest
            or (until is not None and not since < until <= latest)
        ):
            LOGGER.debug("Rejected profit trades; reason=bounds-range")
            return self._json({"error": "invalid range"}, status=400)
        return (
            datetime.fromtimestamp(since, UTC),
            None if until is None else datetime.fromtimestamp(until, UTC),
        )

    def _requested_trade_query(
        self,
        request: web.Request,
    ) -> _TradeQuery | web.Response:
        """The page, order and search a trade list request asks for.

        Each is optional and falls back to the list's first page, newest sale
        first, unsearched. A page past the last is served the last rather
        than refused: the list can shrink between two requests.
        """
        try:
            page = int(request.query.get("page", "1"))
            size = int(request.query.get("size", str(PAGE_SIZE_DEFAULT)))
        except ValueError:
            LOGGER.debug("Rejected profit trades; reason=page-malformed")
            return self._json({"error": "invalid page"}, status=400)
        if page < 1 or not 1 <= size <= PAGE_SIZE_LIMIT:
            LOGGER.debug("Rejected profit trades; reason=page-range")
            return self._json({"error": "invalid page"}, status=400)
        sort = request.query.get("sort", DEFAULT_TRADE_SORT)
        direction = request.query.get("direction", "descending")
        if sort not in TRADE_SORT_KEYS or direction not in (
            "ascending",
            "descending",
        ):
            LOGGER.debug("Rejected profit trades; reason=sort")
            return self._json({"error": "invalid sort"}, status=400)
        search = request.query.get("search", "").strip()
        if len(search) > MAX_TRADE_SEARCH_LENGTH:
            LOGGER.debug("Rejected profit trades; reason=search-length")
            return self._json({"error": "invalid search"}, status=400)
        return _TradeQuery(
            page=page,
            size=size,
            sort=sort,
            descending=direction == "descending",
            search=search,
        )

    async def _profit_trade_exclusion(
        self,
        request: web.Request,
    ) -> web.StreamResponse:
        """Hide or restore one matched trade in the member's realized profit.

        A trade is named by the sale and the purchase it paired, which is
        what stays the same however often the history is matched again.
        """
        session = request[SESSION_KEY]
        try:
            body = await request.json()
        except ValueError:
            LOGGER.debug(
                "Rejected profit trade exclusion; user_id=%s reason=malformed",
                session.user_id,
            )
            return self._json({"error": "invalid request"}, status=400)
        fields = body if isinstance(body, dict) else {}
        sell_id = fields.get("sell_transaction_id")
        buy_id = fields.get("buy_transaction_id")
        excluded = fields.get("excluded")
        if (
            not isinstance(sell_id, str)
            or not isinstance(buy_id, str)
            or not sell_id
            or len(sell_id) > MAX_TRANSACTION_ID_LENGTH
            or len(buy_id) > MAX_TRANSACTION_ID_LENGTH
            or not isinstance(excluded, bool)
        ):
            LOGGER.debug(
                "Rejected profit trade exclusion; user_id=%s reason=fields",
                session.user_id,
            )
            return self._json({"error": "invalid request"}, status=400)
        service = self._bot.profit_service
        if service is None:
            LOGGER.error(
                "Could not store profit trade exclusion; service=unavailable"
            )
            return self._json({"error": "unavailable"}, status=503)
        try:
            changed = await service.set_trade_exclusion(
                session.user_id, sell_id, buy_id, excluded
            )
        except (SQLAlchemyError, ValueError) as exc:
            LOGGER.error(
                "Could not store profit trade exclusion; user_id=%s "
                "error_type=%s",
                session.user_id,
                type(exc).__name__,
            )
            return self._json({"error": "exclusion unavailable"}, status=500)
        # The ids are what the member sent, so they stay out of the log.
        LOGGER.info(
            "Stored profit trade exclusion; user_id=%s excluded=%s "
            "changed=%s",
            session.user_id,
            excluded,
            changed,
        )
        return self._json({"excluded": excluded, "changed": changed})

    async def _profit_exclusion(
        self,
        request: web.Request,
    ) -> web.StreamResponse:
        return await self._profit_exclusion_change(request, "order")

    async def _profit_item_exclusion(
        self,
        request: web.Request,
    ) -> web.StreamResponse:
        return await self._profit_exclusion_change(request, "item")

    async def _profit_exclusion_change(
        self,
        request: web.Request,
        scope: str,
    ) -> web.StreamResponse:
        """Hide or restore one item in the open orders or the realized table.

        Both tables are hidden from the same way and remembered against the
        same account, so they share this handler and differ only in which
        stored set the change lands in.
        """
        session = request[SESSION_KEY]
        try:
            body = await request.json()
        except ValueError:
            LOGGER.debug(
                "Rejected profit %s exclusion; user_id=%s reason=malformed",
                scope,
                session.user_id,
            )
            return self._json({"error": "invalid request"}, status=400)
        item_id = body.get("item_id") if isinstance(body, dict) else None
        excluded = body.get("excluded") if isinstance(body, dict) else None
        if (
            not isinstance(item_id, int)
            or isinstance(item_id, bool)
            or item_id <= 0
            or not isinstance(excluded, bool)
        ):
            LOGGER.debug(
                "Rejected profit %s exclusion; user_id=%s reason=fields",
                scope,
                session.user_id,
            )
            return self._json({"error": "invalid request"}, status=400)
        service = self._bot.profit_service
        if service is None:
            LOGGER.error(
                "Could not store profit %s exclusion; service=unavailable",
                scope,
            )
            return self._json({"error": "unavailable"}, status=503)
        store_change = (
            service.set_item_exclusion
            if scope == "item"
            else service.set_order_exclusion
        )
        try:
            changed = await store_change(session.user_id, item_id, excluded)
        except (SQLAlchemyError, ValueError) as exc:
            LOGGER.error(
                "Could not store profit %s exclusion; user_id=%s "
                "error_type=%s",
                scope,
                session.user_id,
                type(exc).__name__,
            )
            return self._json({"error": "exclusion unavailable"}, status=500)
        LOGGER.info(
            "Stored profit %s exclusion; user_id=%s item_id=%s "
            "excluded=%s changed=%s",
            scope,
            session.user_id,
            item_id,
            excluded,
            changed,
        )
        return self._json(
            {"item_id": item_id, "excluded": excluded, "changed": changed}
        )

    async def _food(self, request: web.Request) -> web.StreamResponse:
        denied = await self._require_food_access(request)
        if denied is not None:
            return denied
        return self._html(FOOD_PAGE)

    async def _resolve_window(
        self,
        request: web.Request,
        ranges: Mapping[str, int],
        subject: str,
        dashboard: str,
    ) -> _Window | web.Response:
        """The window a dashboard request asks for, or the refusal to serve it.

        A request naming no range is asking for the window this member last
        picked, which is what a page opening for the first time sends; naming
        one both draws it and becomes the choice the next visit reopens on.

        ``subject`` names the dashboard in the debug trace and nothing else; no
        part of the query reaches the log.
        """
        session = request[SESSION_KEY]
        now = datetime.now(UTC).timestamp()
        range_key = request.query.get("range")
        if range_key is None:
            return await self._remembered_window(
                session.user_id, ranges, subject, dashboard, now
            )
        if range_key == CUSTOM_RANGE:
            window = self._custom_window(request, now, subject)
        else:
            span = ranges.get(range_key)
            if span is None:
                LOGGER.debug("Rejected %s request; reason=range", subject)
                return self._json({"error": "invalid range"}, status=400)
            window = _Window(key=range_key, since=now - span, until=now)
        if isinstance(window, web.Response):
            return window
        await self._remember_window(session.user_id, dashboard, window)
        return window

    async def _remembered_window(
        self,
        user_id: int,
        ranges: Mapping[str, int],
        subject: str,
        dashboard: str,
        now: float,
    ) -> _Window:
        """The window this member last picked, or the default they get first.

        A stored row naming a preset this page no longer offers, or a custom
        pair that no longer covers anything, is read as no choice at all: the
        page opens on the default rather than on a window nobody chose.
        """
        try:
            stored = await asyncio.to_thread(
                self._bot.raffle_store.get_dashboard_range,
                user_id,
                dashboard,
            )
        except SQLAlchemyError as exc:
            # Remembering is a convenience; failing to read it must not cost
            # the reader the page itself.
            LOGGER.warning(
                "Could not read a remembered %s window; user_id=%s "
                "error_type=%s",
                subject,
                user_id,
                type(exc).__name__,
            )
            stored = None
        if stored is not None and is_servable(stored, ranges):
            if not stored.custom:
                return _Window(
                    key=stored.key,
                    since=now - ranges[stored.key],
                    until=now,
                    remembered=True,
                )
            since = float(stored.start or 0)
            until = min(float(stored.end or 0), now)
            # The same ceiling a window asked for by hand is held to: a row
            # edited outside the page must not turn a page load into a read
            # of the whole history.
            if until > since and until - since <= MAX_CUSTOM_WINDOW_SECONDS:
                LOGGER.debug(
                    "Reopened a remembered %s window; user_id=%s custom=True",
                    subject,
                    user_id,
                )
                return _Window(
                    key=CUSTOM_RANGE,
                    since=since,
                    until=until,
                    remembered=True,
                )
        LOGGER.debug(
            "Served the default %s window; user_id=%s stored=%s",
            subject,
            user_id,
            stored is not None,
        )
        return _Window(
            key=DEFAULT_RANGE,
            since=now - ranges[DEFAULT_RANGE],
            until=now,
        )

    async def _remember_window(
        self,
        user_id: int,
        dashboard: str,
        window: _Window,
    ) -> None:
        """Keep the window a member just picked for their next visit.

        A custom pair is stored by the edges the reader picked rather than by
        the stretch that was drawn between them: a pair closing at the end of
        today is drawn out to the present, and storing that instant would
        reopen the window there tomorrow instead of covering the day they
        asked for.
        """
        picked_end = window.until if window.picked_until is None else (
            window.picked_until
        )
        stored = StoredRange(
            key=window.key,
            start=int(window.since) if window.key == CUSTOM_RANGE else None,
            end=int(picked_end) if window.key == CUSTOM_RANGE else None,
        )
        try:
            await asyncio.to_thread(
                self._bot.raffle_store.set_dashboard_range,
                user_id,
                dashboard,
                stored,
            )
        except (SQLAlchemyError, ValueError) as exc:
            # As above: the reader still gets the window they picked, they
            # just will not be put back on it next time.
            LOGGER.warning(
                "Could not remember a %s window; user_id=%s error_type=%s",
                dashboard,
                user_id,
                type(exc).__name__,
            )

    def _custom_window(
        self,
        request: web.Request,
        now: float,
        subject: str,
    ) -> _Window | web.Response:
        """The window a pair of ``start`` and ``end`` epoch seconds asks for.

        Both bounds are whole seconds the page computed from the dates the
        reader picked, so the pair is read as integers and anything else is
        refused rather than coerced. A whole number too large to be a float is
        refused with them: Python holds it happily, and the window is carried
        as seconds from the epoch the rest of the way.
        """
        try:
            since = float(int(request.query["start"]))
            requested_end = float(int(request.query["end"]))
        except (KeyError, ValueError, OverflowError):
            LOGGER.debug("Rejected %s request; reason=custom-bounds", subject)
            return self._json({"error": "invalid range"}, status=400)
        # Nothing has been recorded for a moment that has not happened, so a
        # window running past the present stops there instead of drawing a flat
        # run out to it.
        until = min(requested_end, now)
        if until <= since:
            LOGGER.debug("Rejected %s request; reason=custom-order", subject)
            return self._json({"error": "invalid range"}, status=400)
        # The edge the reader picked is the one held to the ceiling, because
        # it is the one that is remembered; the stretch drawn today is only
        # as much of it as has happened.
        if requested_end - since > MAX_CUSTOM_WINDOW_SECONDS:
            LOGGER.debug("Rejected %s request; reason=custom-span", subject)
            return self._json({"error": "invalid range"}, status=400)
        LOGGER.debug(
            "Accepted a custom %s window; days=%s ended_early=%s",
            subject,
            int((until - since) // 86400),
            until < requested_end,
        )
        return _Window(
            key=CUSTOM_RANGE,
            since=since,
            until=until,
            picked_until=requested_end,
        )

    async def _food_data(self, request: web.Request) -> web.StreamResponse:
        denied = await self._require_food_access(request)
        if denied is not None:
            return denied
        window = await self._resolve_window(
            request, FEAST_USAGE_RANGES, "feast usage", FOOD_DASHBOARD
        )
        if isinstance(window, web.Response):
            return window

        # get_feast_stock_series is synchronous SQLite sharing the Discord
        # client's event loop, so run it off-loop like the calendar query.
        #
        # The daily cost charts price each feast used at what the restock it
        # came from cost, first in, first out, so the shelf has to be replayed
        # from the first count ever recorded: stock bought before any shorter
        # read would otherwise count as having cost nothing. Everything else
        # on the page is about the window itself and is built from the slice
        # of that history which falls inside it.
        history = await asyncio.to_thread(
            self._bot.raffle_store.get_feast_stock_series,
            FEAST_HISTORY_ORIGIN,
            window.until,
        )
        series = {
            feast_id: window_series(item, window.since)
            for feast_id, item in history.items()
        }
        # Who deposited, and what each restock cost, are read alongside the
        # counts: the Additions table is one row per observed rise, carrying
        # both. Neither read is allowed to cost the reader the chart, so a
        # failure leaves those columns blank rather than failing the page.
        restocks = await self._feast_restocks(window)
        # A feast eaten inside the window may have been bought long before
        # it, so the costs are read for every restock in the history, and the
        # Additions table takes the window's own rises from the same map.
        history_additions = {
            feast_id: feast_additions(item)
            for feast_id, item in history.items()
        }
        additions = {
            feast_id: feast_additions(item)
            for feast_id, item in series.items()
        }
        costs = await self._feast_addition_costs(history_additions)
        days = {
            feast_id: feast_day_series(
                feast_consumptions(item, costs),
                window.since,
                window.until,
            )
            for feast_id, item in history.items()
        }
        payload = [
            self._serialize_feast(
                feast,
                series,
                additions.get(feast.guild_storage_id, []),
                [
                    restock
                    for restock in restocks
                    if restock.guild_storage_id == feast.guild_storage_id
                ],
                costs,
                window.since,
                days.get(feast.guild_storage_id, []),
            )
            for feast in TRACKED_FEASTS
        ]
        LOGGER.debug(
            "Served feast usage; range=%s feasts=%s samples=%s removals=%s "
            "additions=%s deposits=%s priced=%s days=%s",
            window.key,
            len(payload),
            sum(len(item.samples) for item in series.values()),
            sum(len(feast_removals(item)) for item in series.values()),
            sum(len(item) for item in additions.values()),
            len(restocks),
            len(costs),
            sum(len(item) for item in days.values()),
        )
        return self._json(
            {
                "range": window.key,
                # Whether this is the window the member last picked rather
                # than the default, so the page can adopt it without asking
                # for one it already had.
                "remembered": window.remembered,
                "since": window.since,
                "now": window.until,
                "feasts": payload,
            }
        )

    async def _feast_restocks(self, window: _Window) -> list[FeastRestock]:
        """The feast deposits logged inside a window, or none of them.

        The chart and the removals table are what the page is read for, so a
        ledger that cannot be read leaves the Additions table unattributed
        instead of failing the whole request.
        """
        try:
            return await asyncio.to_thread(
                self._bot.raffle_store.get_feast_restocks,
                window.since,
                window.until,
            )
        except SQLAlchemyError as exc:
            LOGGER.warning(
                "Could not read feast deposits; error_type=%s",
                type(exc).__name__,
            )
            return []

    async def _feast_addition_costs(
        self,
        additions: Mapping[int, Sequence[FeastAddition]],
    ) -> dict[int, int]:
        """What each restock in ``additions`` cost, as far as it is recorded.

        Read in one go across every feast, and forgiving in the same way the
        deposits above are: an unreadable cost table leaves the column empty
        rather than taking the page with it.
        """
        log_ids = [
            addition.log_id
            for feast_additions_ in additions.values()
            for addition in feast_additions_
        ]
        if not log_ids:
            return {}
        try:
            return await asyncio.to_thread(
                self._bot.raffle_store.get_feast_addition_costs,
                log_ids,
            )
        except SQLAlchemyError as exc:
            LOGGER.warning(
                "Could not read feast restock costs; error_type=%s",
                type(exc).__name__,
            )
            return {}

    @staticmethod
    def _serialize_feast(
        feast: Feast,
        series: dict[int, FeastStockSeries],
        additions: Sequence[FeastAddition],
        restocks: Sequence[FeastRestock],
        costs: Mapping[int, int],
        window_since: float,
        days: Sequence[FeastDayPoint],
    ) -> dict[str, object]:
        item = series.get(feast.guild_storage_id)
        if item is None:
            points: list[dict[str, object]] = []
            removals: list[dict[str, object]] = []
        else:
            points = [
                {"t": sample.recorded_at, "count": sample.count}
                for sample in item.samples
            ]
            # feast_removals returns oldest first; the table shows newest first.
            removals = [
                {
                    "t": removal.recorded_at,
                    "amount": removal.amount,
                    "remaining": removal.remaining,
                }
                for removal in reversed(feast_removals(item))
            ]
        # Additions are turned round the same way, and each carries the names
        # the guild log gives it and the cost an officer recorded - null
        # where nobody has, which is the row the page marks.
        served_additions = [
            {
                "log_id": addition.log_id,
                "t": addition.recorded_at,
                "amount": addition.amount,
                "remaining": addition.remaining,
                "users": depositors_for_addition(
                    addition, restocks, window_since
                ),
                "cost": costs.get(addition.log_id),
            }
            for addition in reversed(additions)
        ]
        return {
            "id": feast.guild_storage_id,
            "name": feast.name,
            "points": points,
            "removals": removals,
            "additions": served_additions,
            # One entry per UTC day of the drawn window, oldest first, each
            # carrying the day's own figures and the rolling averages ending
            # on it. ``cost`` is what the feasts used that day had cost,
            # first in, first out - the cost of what was eaten, not of what
            # was bought.
            "days": [
                {
                    "t": day.day,
                    "used": day.used,
                    "used_avg": day.used_average,
                    "cost": day.cost,
                    "cost_avg": day.cost_average,
                }
                for day in days
            ],
        }

    async def _food_cost(self, request: web.Request) -> web.StreamResponse:
        """Record what one observed restock cost.

        The window the row was read in does not come into it: a cost is filed
        against the stock log row the restock was observed as, so it stays
        with that restock however the page is later drawn.
        """
        denied = await self._require_food_access(request)
        if denied is not None:
            return denied
        session = request[SESSION_KEY]
        try:
            body = await request.json()
        except ValueError:
            LOGGER.debug(
                "Rejected a feast restock cost; user_id=%s reason=malformed",
                session.user_id,
            )
            return self._json({"error": "invalid request"}, status=400)
        log_id = body.get("log_id") if isinstance(body, dict) else None
        cost = body.get("cost") if isinstance(body, dict) else None
        if (
            not isinstance(log_id, int)
            or isinstance(log_id, bool)
            or log_id <= 0
            or not isinstance(cost, int)
            or isinstance(cost, bool)
            or cost < 0
            or cost > MAX_FEAST_COST_COPPER
        ):
            LOGGER.debug(
                "Rejected a feast restock cost; user_id=%s reason=fields",
                session.user_id,
            )
            return self._json({"error": "invalid request"}, status=400)
        try:
            stored = await asyncio.to_thread(
                self._bot.raffle_store.set_feast_addition_cost,
                log_id,
                cost,
                session.user_id,
            )
        except (SQLAlchemyError, ValueError) as exc:
            LOGGER.error(
                "Could not store a feast restock cost; user_id=%s "
                "error_type=%s",
                session.user_id,
                type(exc).__name__,
            )
            return self._json({"error": "cost unavailable"}, status=500)
        if not stored:
            LOGGER.info(
                "Rejected a feast restock cost; user_id=%s reason=unknown-row",
                session.user_id,
            )
            return self._json({"error": "unknown restock"}, status=404)
        LOGGER.info(
            "Stored a feast restock cost; user_id=%s log_id=%s",
            session.user_id,
            log_id,
        )
        return self._json({"log_id": log_id, "cost": cost})

    async def _roster(self, request: web.Request) -> web.StreamResponse:
        denied = await self._require_roster_access(request)
        if denied is not None:
            return denied
        return self._html(ROSTER_PAGE)

    async def _roster_data(self, request: web.Request) -> web.StreamResponse:
        denied = await self._require_roster_access(request)
        if denied is not None:
            return denied
        window = await self._resolve_window(
            request, ROSTER_RANGES, "roster history", ROSTER_DASHBOARD
        )
        if isinstance(window, web.Response):
            return window

        # Both reads are synchronous SQLite on the Discord client's event
        # loop, so they go to a worker thread like the calendar's query. The
        # store pools its connections per thread, so one thread is safe.
        anchor = await asyncio.to_thread(
            self._bot.raffle_store.get_last_member_count
        )
        # Events are read from the earlier of the window and the anchor: the
        # count at any moment is measured by walking the events between it and
        # the anchor, so an anchor older than the window still needs the
        # events that stand between them. An anchor newer than the window's end
        # needs the ones after it just as much, and those are read anyway
        # because the query has no upper bound.
        lookback = (
            window.since
            if anchor is None
            else min(window.since, anchor.recorded_at)
        )
        events = await asyncio.to_thread(
            self._bot.raffle_store.get_membership_events,
            lookback,
        )
        series = build_roster_series(
            events, anchor, window.since, window.until
        )
        LOGGER.debug(
            "Served roster history; range=%s events=%s joins=%s leaves=%s "
            "kicks=%s points=%s counted=%s",
            window.key,
            len(series.events),
            series.joins,
            series.leaves,
            series.kicks,
            len(series.points),
            anchor is not None,
        )
        return self._json(
            {
                "range": window.key,
                # Whether this is the window the member last picked rather
                # than the default, so the page can adopt it without asking
                # for one it already had.
                "remembered": window.remembered,
                "since": window.since,
                "now": window.until,
                # The count as it stood at the window's end, or None when none
                # has ever been observed and the line is therefore empty.
                "member_count": (
                    series.points[-1].member_count if series.points else None
                ),
                "points": [
                    {"t": point.at, "count": point.member_count}
                    for point in series.points
                ],
                # Newest first: the table below the chart reads like the
                # channel it was built from.
                "events": [
                    self._serialize_roster_event(event)
                    for event in reversed(series.events)
                ],
                "joins": series.joins,
                "leaves": series.leaves,
                "kicks": series.kicks,
            }
        )

    def clear_pending_invites(self) -> None:
        """Drop the cached pending-invite payload.

        The guild the list is read from and the forum its Discord matches come
        from are settings, and this server outlives a change to either, so the
        bot calls this rather than letting the old guild's invites be served
        for the rest of the TTL.
        """
        had_cache = self._pending_invites is not None
        self._pending_invites = None
        LOGGER.debug("Cleared the pending invite cache; had_cache=%s", had_cache)

    async def _pending_data(self, request: web.Request) -> web.StreamResponse:
        denied = await self._require_roster_access(request)
        if denied is not None:
            return denied
        if not self._bot.gw2_api_enabled:
            # The startup warning already named the settings this needs, so
            # the page is told the section is off rather than shown an error.
            missing = self._bot._config.missing_gw2_api_settings
            LOGGER.debug(
                "Served pending invites; available=false reason=gw2-api-unset "
                "missing=%s",
                len(missing),
            )
            # The settings are named, not merely counted, so the section can
            # tell the reader which /settings subcommands turn it on - the same
            # thing a command that needs the GW2 API replies with.
            return self._json(
                {"available": False, "invites": [], "missing": list(missing)}
            )

        cached = self._pending_invites
        if cached is not None and time.monotonic() < cached[1]:
            LOGGER.debug(
                "Served pending invites; available=true cached=true "
                "invites=%s",
                len(cached[0]),
            )
            # Only a list built from a forum that was read is ever cached, so
            # a cache hit is always a matched one.
            return self._json(
                {"available": True, "invites": cached[0], "matched": True}
            )

        try:
            pending = await self._bot.build_pending_invite_entries()
        except (
            aiohttp.ClientError,
            TimeoutError,
            SQLAlchemyError,
            RuntimeError,
        ) as exc:
            LOGGER.warning(
                "Could not serve pending invites; error_type=%s",
                type(exc).__name__,
            )
            return self._json({"error": "unavailable"}, status=503)

        names = await self._display_names(
            {
                entry.discord_user_id
                for entry in pending.entries
                if entry.discord_user_id is not None
            }
        )
        invited_at = {
            username: moment.timestamp()
            for username, moment in pending.invited_at.items()
        }
        invites: list[dict[str, object]] = [
            {
                "name": entry.username,
                # The mention a Discord message carries is unreadable on a web
                # page, so the matched account is named instead. An account
                # with no matching application post has no Discord name to
                # show, and the page says so in its own words.
                "discord_name": (
                    None
                    if entry.discord_user_id is None
                    else names.get(entry.discord_user_id, UNKNOWN_NAME)
                ),
                # A moment rather than an age, the way every other timestamp
                # this site serves is: the page works out how long ago it was
                # from the reader's own clock, so a row served from the cache
                # five minutes later still reads correctly. An account the GW2
                # API dated with nothing carries null, and the page says so
                # rather than showing an age it does not have.
                "invited_at": invited_at.get(entry.username),
            }
            for entry in sorted(
                pending.entries,
                key=lambda entry: (entry.username.casefold(), entry.username),
            )
        ]
        # A name Discord could not answer for is absent from the resolved
        # names, and _display_names deliberately does not cache it so the next
        # request retries. Caching the payload built from it would undo
        # exactly that, pinning a matched applicant to "Unknown" for the rest
        # of the TTL. The answer's own membership says which ids resolved, so
        # a member genuinely called "Unknown" is not mistaken for a failure.
        named = all(
            entry.discord_user_id in names
            for entry in pending.entries
            if entry.discord_user_id is not None
        )
        if pending.forum_read and named:
            self._pending_invites = (
                invites,
                time.monotonic() + PENDING_INVITE_CACHE_TTL_SECONDS,
            )
        LOGGER.debug(
            "Served pending invites; available=true cached=false invites=%s "
            "matched=%s forum_read=%s named=%s",
            len(invites),
            sum(1 for invite in invites if invite["discord_name"] is not None),
            pending.forum_read,
            named,
        )
        # An unread forum leaves every account unmatched for a reason that has
        # nothing to do with the accounts, so the page is told the difference
        # rather than calling them all confirmed non-matches - and an answer
        # that says nothing is not kept for the next five minutes either.
        return self._json(
            {
                "available": True,
                "invites": invites,
                "matched": pending.forum_read,
            }
        )

    @staticmethod
    def _serialize_roster_event(event: RosterEvent) -> dict[str, object]:
        return {
            "t": event.occurred_at,
            "kind": event.kind,
            "name": event.username,
            "actor": event.actor,
            "count": event.member_count,
            "imported": event.imported,
        }

    async def _gold(self, request: web.Request) -> web.StreamResponse:
        denied = await self._require_gold_access(request)
        if denied is not None:
            return denied
        return self._html(GOLD_PAGE)

    async def _gold_data(self, request: web.Request) -> web.StreamResponse:
        denied = await self._require_gold_access(request)
        if denied is not None:
            return denied
        window = await self._resolve_window(
            request, GOLD_RANGES, "gold history", GOLD_DASHBOARD
        )
        if isinstance(window, web.Response):
            return window

        # Both reads are synchronous SQLite on the Discord client's event
        # loop, so they go to a worker thread like the calendar's query. The
        # store pools its connections per thread, so one thread is safe.
        anchor = await asyncio.to_thread(
            self._bot.raffle_store.get_last_stash_balance
        )
        # Movements are read from the earlier of the window and the anchor:
        # the balance at any moment is measured by walking the movements
        # between it and the anchor, so an anchor older than the window still
        # needs the movements that stand between them. An anchor newer than
        # the window's end needs the ones after it just as much, and those are
        # read anyway because the query has no upper bound.
        lookback = (
            window.since
            if anchor is None
            else min(window.since, anchor.recorded_at)
        )
        movements = await asyncio.to_thread(
            self._bot.raffle_store.get_gold_movements,
            lookback,
        )
        series = build_gold_series(
            movements, anchor, window.since, window.until
        )
        LOGGER.debug(
            "Served gold history; range=%s movements=%s points=%s "
            "anchored=%s",
            window.key,
            len(series.movements),
            len(series.points),
            anchor is not None,
        )
        return self._json(
            {
                "range": window.key,
                # Whether this is the window the member last picked rather
                # than the default, so the page can adopt it without asking
                # for one it already had.
                "remembered": window.remembered,
                "since": window.since,
                "now": window.until,
                # The balance as it stood at the window's end, or None when
                # none has ever been observed and the line is therefore empty.
                "coins": (
                    series.points[-1].coins if series.points else None
                ),
                "points": [
                    {"t": point.at, "coins": point.coins}
                    for point in series.points
                ],
                # Newest first: the table below the chart reads like a bank
                # statement.
                "movements": [
                    self._serialize_gold_movement(movement)
                    for movement in reversed(series.movements)
                ],
                "deposited": series.deposited,
                "withdrawn": series.withdrawn,
                "net": series.net,
            }
        )

    @staticmethod
    def _serialize_gold_movement(movement: GoldEvent) -> dict[str, object]:
        return {
            "t": movement.occurred_at,
            "operation": movement.operation,
            "name": movement.username,
            "coins": movement.coins,
            "after": movement.coins_after,
        }

    async def _event_stats(self, request: web.Request) -> web.StreamResponse:
        denied = await self._require_events_access(request)
        if denied is not None:
            return denied
        return self._html(EVENTS_PAGE)

    async def _event_stats_data(
        self,
        request: web.Request,
    ) -> web.StreamResponse:
        denied = await self._require_events_access(request)
        if denied is not None:
            return denied
        window = await self._resolve_window(
            request, EVENT_STATS_RANGES, "event statistics", EVENTS_DASHBOARD
        )
        if isinstance(window, web.Response):
            return window

        # Synchronous SQLite on the Discord client's event loop, so it goes to
        # a worker thread like the calendar's query. Only the runs that ended
        # inside the window are read: every figure the page draws is about
        # that window, the cumulative line included.
        runs = await asyncio.to_thread(
            self._bot.event_store.get_event_runs,
            window.since,
            window.until,
        )
        commanders = await self._commander_roster()
        stats = build_event_stats(runs, commanders or ())
        completions = await self._mentee_completions(
            datetime.now(UTC).timestamp()
        )
        names = await self._display_names(
            {
                *stats.top_commanders,
                *(row.discord_user_id for row in stats.commanders),
                *(point.leader_discord_id for point in stats.points),
                *(row.discord_user_id for row in stats.mentees),
                *(
                    group.leader_discord_id
                    for group in (
                        *stats.without_mentee,
                        *stats.without_requirements,
                    )
                ),
            }
        )
        payload = self._serialize_event_stats(
            stats, names, completions, commanders is not None
        )
        LOGGER.debug(
            "Served event statistics; range=%s runs=%s minutes=%s "
            "participants=%s commanders_tied=%s commanders=%s "
            "commander_roster=%s mentees=%s without_mentee=%s "
            "without_requirements=%s all_time=%s",
            window.key,
            stats.runs,
            stats.total_minutes,
            stats.participants,
            len(stats.top_commanders),
            len(stats.commanders),
            commanders is not None,
            len(stats.mentees),
            len(stats.without_mentee),
            len(stats.without_requirements),
            completions is not None,
        )
        return self._json(
            {
                "range": window.key,
                # Whether this is the window the member last picked rather
                # than the default, so the page can adopt it without asking
                # for one it already had.
                "remembered": window.remembered,
                "since": window.since,
                "now": window.until,
                **payload,
            }
        )

    async def _commander_roster(self) -> dict[int, str] | None:
        """Everyone holding the role /event new needs, by display name.

        None when Discord would not list the server's members, which the page
        reads as a table of only the commanders who led a run. A failure is
        answered with the last list read, if there is one, and re-armed for a
        short backoff, so neither an outage nor a missing intent costs a
        request on every page load.
        """
        cached = self._commanders
        if cached is not None and time.monotonic() < cached[1]:
            return cached[0]
        roster = await self._list_role_holders(
            self._config.event_create_role_id
        )
        if roster is None:
            stale = None if cached is None else cached[0]
            self._commanders = (
                stale,
                time.monotonic() + MEMBERSHIP_FAILURE_BACKOFF_SECONDS,
            )
            return stale
        self._commanders = (
            roster,
            time.monotonic() + COMMANDER_ROSTER_CACHE_TTL_SECONDS,
        )
        # The member list carries every holder's name, so the tables are
        # named from it rather than with a member lookup apiece.
        named_at = time.monotonic()
        for user_id, name in roster.items():
            self._names[user_id] = (name, named_at)
        return roster

    async def _list_role_holders(self, role_id: int) -> dict[int, str] | None:
        """Every member of the server holding ``role_id``, or None.

        The bot connects without the members intent, so discord.py will not
        page through the member list for it: ``Guild.fetch_members`` refuses
        outright. The REST endpoint behind it only needs the Server Members
        Intent switched on for the application in the Developer Portal, so it
        is called directly. Asking for the intent when connecting instead
        would stop every deployment without that switch from connecting at
        all.
        """
        guild_id = self._config.discord_command_guild_id
        holders: dict[int, str] = {}
        pages = 0
        scanned = 0
        after: int | None = None
        try:
            while True:
                page = await self._bot.http.get_members(
                    guild_id, MEMBER_LIST_PAGE_SIZE, after
                )
                pages += 1
                scanned += len(page)
                for entry in page:
                    user = entry["user"]
                    roles = {int(role) for role in entry["roles"]}
                    # @everyone shares the server's id and is left out of
                    # every member's roles here, though discord.py adds it
                    # back, so /event new lets everyone through when it is
                    # the role set.
                    if role_id != guild_id and role_id not in roles:
                        continue
                    # The order Discord itself shows a member by: their
                    # server nickname, their display name, their username.
                    holders[int(user["id"])] = (
                        entry.get("nick")
                        or user.get("global_name")
                        or user["username"]
                    )
                if len(page) < MEMBER_LIST_PAGE_SIZE:
                    break
                # The next page starts after the highest id this one held.
                after = max(int(entry["user"]["id"]) for entry in page)
        except discord.Forbidden as exc:
            LOGGER.warning(
                "Could not list event commanders; Discord refused the member "
                "list, which needs the Server Members Intent switched on in "
                "the Discord Developer Portal; failure=%s",
                discord_failure_signature(exc),
            )
            return None
        except (
            discord.HTTPException,
            aiohttp.ClientError,
            TimeoutError,
        ) as exc:
            LOGGER.warning(
                "Could not list event commanders; pages=%s error_type=%s "
                "status=%s",
                pages,
                type(exc).__name__,
                getattr(exc, "status", "unknown"),
            )
            return None
        LOGGER.debug(
            "Listed event commanders; pages=%s members=%s commanders=%s",
            pages,
            scanned,
            len(holders),
        )
        return holders

    async def _mentee_completions(self, until: float) -> dict[int, int] | None:
        """Every member's mentee runs over the whole history, or None.

        The one figure on the events page that reaches past its window, so a
        read that fails leaves that column unknown rather than taking the
        window's own figures with it.
        """
        try:
            return await asyncio.to_thread(
                self._bot.event_store.get_mentee_completions,
                until,
            )
        except SQLAlchemyError as exc:
            LOGGER.warning(
                "Could not read mentee completions; error_type=%s",
                type(exc).__name__,
            )
            return None

    @staticmethod
    def _serialize_event_stats(
        stats: EventStats,
        names: Mapping[int, str],
        completions: Mapping[int, int] | None,
        commanders_complete: bool,
    ) -> dict[str, object]:
        def name(user_id: int) -> str:
            return names.get(user_id, UNKNOWN_NAME)

        def group(entry: EventRunGroup) -> dict[str, object]:
            return {
                "title": entry.title,
                "category": entry.category,
                "commander": name(entry.leader_discord_id),
                "runs": entry.runs,
                "last": entry.last_ended_at,
            }

        # Resolved names order the ties, so a table with two members on the
        # same counts reads alphabetically rather than by Discord id.
        commanders = sorted(
            stats.commanders,
            key=lambda row: (-row.runs, name(row.discord_user_id).casefold()),
        )
        mentees = sorted(
            stats.mentees,
            key=lambda row: (
                -row.completed,
                -row.asked,
                name(row.discord_user_id).casefold(),
            ),
        )
        return {
            "runs": stats.runs,
            "minutes": stats.total_minutes,
            "participants": stats.participants,
            "top_commanders": sorted(
                (name(user_id) for user_id in stats.top_commanders),
                key=str.casefold,
            ),
            "top_commander_runs": stats.top_commander_runs,
            "commanders": [
                {"commander": name(row.discord_user_id), "runs": row.runs}
                for row in commanders
            ],
            # False when Discord would not list the role's holders, so the
            # table holds only the commanders who led a run and says so.
            "commanders_complete": commanders_complete,
            # Oldest first, one per run, each carrying the running count the
            # line reaches when that run ended.
            "points": [
                {
                    "t": point.at,
                    "count": point.runs,
                    "title": point.title,
                    "commander": name(point.leader_discord_id),
                }
                for point in stats.points
            ],
            "mentees": [
                {
                    "name": name(row.discord_user_id),
                    "asked": row.asked,
                    "completed": row.completed,
                    # Null when the history could not be read, which the page
                    # shows as unknown rather than as none.
                    "completed_all_time": (
                        None
                        if completions is None
                        else completions.get(
                            row.discord_user_id, row.completed
                        )
                    ),
                }
                for row in mentees
            ],
            "without_mentee": [group(entry) for entry in stats.without_mentee],
            "without_requirements": [
                group(entry) for entry in stats.without_requirements
            ],
        }

    async def _events(self, request: web.Request) -> web.StreamResponse:
        try:
            range_start = datetime.fromtimestamp(
                int(request.query["start"]),
                UTC,
            )
            range_end = datetime.fromtimestamp(int(request.query["end"]), UTC)
        except (KeyError, ValueError, OverflowError, OSError):
            LOGGER.debug("Rejected calendar range request; reason=malformed")
            return self._json({"error": "invalid range"}, status=400)
        if range_end <= range_start or range_end - range_start > timedelta(
            days=MAX_RANGE_DAYS
        ):
            LOGGER.debug("Rejected calendar range request; reason=span")
            return self._json({"error": "invalid range"}, status=400)
        entry_filter = self._requested_entry_filter(request)
        if entry_filter is None:
            return self._json({"error": "invalid filter"}, status=400)

        session = request[SESSION_KEY]
        # calendar_entries is synchronous SQLite plus a bounded but non-trivial
        # recurrence projection, and this server shares the Discord client's
        # event loop. Running it inline stalls the gateway, the signup buttons
        # and the event scheduler for the length of the query, so hand it to a
        # worker thread. The store's SQLite connections are pooled per thread,
        # so it is safe to touch from one.
        entries = await asyncio.to_thread(
            calendar_entries,
            self._bot.event_store,
            self._bot.event_timezone,
            range_start,
            range_end,
            datetime.now(UTC),
            viewer_discord_id=session.user_id,
            entry_filter=entry_filter,
        )
        payload = await self._serialize_entries(entries)
        LOGGER.debug(
            "Served calendar range; days=%s entries=%s projected=%s",
            (range_end - range_start).days,
            len(payload),
            sum(1 for entry in entries if entry.projected),
        )
        return self._json(
            {"entries": payload, "groups": self._ping_groups()}
        )

    async def _event_list(self, request: web.Request) -> web.StreamResponse:
        """One page of the calendar's list view."""
        try:
            list_start = datetime.fromtimestamp(
                int(request.query["start"]),
                UTC,
            )
            # Refuses a start whose last page no calendar can hold.
            list_end = list_start + LIST_HORIZON
            loaded = int(request.query.get("loaded", "0"))
            after = self._requested_list_cursor(request)
        except (KeyError, ValueError, OverflowError, OSError):
            LOGGER.debug("Rejected event list request; reason=malformed")
            return self._json({"error": "invalid list"}, status=400)
        if not 0 <= loaded < LIST_MAX_ENTRIES or (
            after is not None
            and not list_start.timestamp() <= after[0] < list_end.timestamp()
        ):
            LOGGER.debug("Rejected event list request; reason=position")
            return self._json({"error": "invalid list"}, status=400)
        entry_filter = self._requested_entry_filter(request)
        if entry_filter is None:
            return self._json({"error": "invalid filter"}, status=400)

        # Off the event loop for the reason the range query is.
        page = await asyncio.to_thread(
            event_list_page,
            self._bot.event_store,
            self._bot.event_timezone,
            list_start,
            datetime.now(UTC),
            after=after,
            loaded=loaded,
            viewer_discord_id=request[SESSION_KEY].user_id,
            entry_filter=entry_filter,
        )
        payload = await self._serialize_entries(page.entries)
        LOGGER.debug(
            "Served event list page; loaded=%s entries=%s more=%s",
            loaded,
            len(payload),
            page.next_cursor is not None,
        )
        return self._json(
            {
                "entries": payload,
                "groups": self._ping_groups(),
                "next": (
                    None
                    if page.next_cursor is None
                    else f"{page.next_cursor[0]}.{page.next_cursor[1]}"
                ),
                "reached_limit": page.reached_limit,
            }
        )

    @staticmethod
    def _requested_list_cursor(request: web.Request) -> ListCursor | None:
        """Where the list picks up, or None for its first page.

        Raises ValueError for anything but the position a page answered with.
        """
        raw = request.query.get("after")
        if raw is None:
            return None
        start_epoch, event_id = raw.split(".")
        return (int(start_epoch), int(event_id))

    @staticmethod
    def _requested_entry_filter(request: web.Request) -> EntryFilter | None:
        """The filters a calendar request carries, or None when malformed."""
        raw_groups = request.query.get("groups", "")
        parts = raw_groups.split(",") if raw_groups else []
        if len(parts) > MAX_EVENT_PING_ROLES or not all(
            part.isascii() and part.isdigit() and len(part) <= 20
            for part in parts
        ):
            LOGGER.debug("Rejected calendar filter; reason=groups")
            return None
        return EntryFilter(
            ping_role_ids=frozenset(int(part) for part in parts),
            signed_up_only=request.query.get("mine") == "1",
        )

    def _ping_groups(self) -> list[dict[str, str]]:
        """The groups events can ping, as the calendar's filter lists them.

        Read from the bot's settings on every request rather than from the
        configuration this server started with: /settings roles event_ping
        takes effect without a restart. The ids go out as text because a
        Discord id is larger than a JSON number can carry exactly.
        """
        guild = self._bot.get_guild(self._config.discord_command_guild_id)
        if guild is None:
            LOGGER.debug("Listed no calendar groups; reason=guild_unavailable")
            return []
        groups = [
            {"id": str(role_id), "name": ping_group_label(role.name)}
            for role_id in self._bot._config.event_ping_role_ids
            if (role := guild.get_role(role_id)) is not None
        ]
        groups.sort(key=lambda group: group["name"].casefold())
        return groups

    async def _serialize_entries(
        self,
        entries: Sequence[CalendarEntry],
    ) -> list[dict[str, object]]:
        names = await self._display_names(
            {entry.leader_discord_id for entry in entries}
        )
        return [self._serialize_entry(entry, names) for entry in entries]

    def _serialize_entry(
        self,
        entry: CalendarEntry,
        names: dict[int, str],
    ) -> dict[str, object]:
        return {
            "event_id": entry.event_id,
            "occurrence_id": entry.occurrence_id,
            "title": entry.title,
            "category": entry.category,
            "description": entry.description,
            "requirements": entry.requirements,
            "start_epoch": entry.start_epoch,
            "duration_minutes": entry.duration_minutes,
            "leader_name": names.get(entry.leader_discord_id, UNKNOWN_NAME),
            "status": entry.status,
            "projected": entry.projected,
            "active_count": entry.active_count,
            "waitlist_count": entry.waitlist_count,
            "roles": [
                {"label": tally.label, "count": tally.count}
                for tally in entry.roles
            ],
            "capacity_total": entry.capacity_total,
            # Only the reader's own place, so the response names nobody else
            # on the roster.
            "viewer_signup": (
                None
                if entry.viewer_signup is None
                else {
                    "role": entry.viewer_signup.role,
                    "waitlisted": entry.viewer_signup.waitlisted,
                    "automatic": entry.viewer_signup.automatic,
                }
            ),
        }

    async def _display_names(self, user_ids: set[int]) -> dict[int, str]:
        """Resolve every leader name for one response.

        Cache misses are resolved concurrently so a cold cache costs one
        round trip rather than one per leader in series.
        """
        now = time.monotonic()
        resolved: dict[int, str] = {}
        missing: list[int] = []
        for user_id in user_ids:
            cached = self._names.get(user_id)
            if (
                cached is not None
                and now - cached[1] < NAME_CACHE_TTL_SECONDS
            ):
                resolved[user_id] = cached[0]
            else:
                missing.append(user_id)
        if not missing:
            return resolved
        names = await asyncio.gather(
            *(self._resolve_display_name(user_id) for user_id in missing)
        )
        for user_id, name in zip(missing, names, strict=True):
            if name is None:
                # A failed lookup is never cached, so one transient Discord
                # error cannot pin a leader to "Unknown" for the whole TTL -
                # and it is left out of the answer rather than rendered as
                # "Unknown" in it, so a caller can tell a name that could not
                # be read from a member actually called that. Callers
                # substitute UNKNOWN_NAME for an id that is missing here.
                continue
            self._names[user_id] = (name, time.monotonic())
            resolved[user_id] = name
        LOGGER.debug(
            "Resolved display names; cached=%s requested=%s resolved=%s",
            len(resolved) - sum(1 for user_id in missing if user_id in resolved),
            len(missing),
            len(resolved),
        )
        return resolved

    async def _resolve_display_name(self, user_id: int) -> str | None:
        """Return the display name, or None when Discord cannot be reached."""
        return await resolve_display_name(
            self._bot,
            self._bot.get_guild(self._config.discord_command_guild_id),
            user_id,
        )
