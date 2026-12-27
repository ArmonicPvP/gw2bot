import base64
import json
import logging
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from factories import (
    config_from_env,
    feast_deposit,
    forbidden_error,
    not_found_error,
    unknown_guild_error,
)
from gw2bot.bot import Gw2Bot
from gw2bot.config import Config
from gw2bot.core.dashboard_ranges import StoredRange
from gw2bot.events.models import (
    AutoSignupChoice,
    EventCategory,
    EventRole,
    EventStatus,
    RepeatFrequency,
)
from gw2bot.events.store import EventStore
from gw2bot.raffle import RaffleStore
from gw2bot.web import auth
from gw2bot.web import server as server_module
from gw2bot.config import DEFAULT_RAFFLE_DRAW_ROLE_ID as FOOD_PAGE_ROLE_ID
from gw2bot.config import DEFAULT_EVENT_CREATE_ROLE_ID as EVENT_CREATE_ROLE_ID
from gw2bot.gold import DEPOSIT, WITHDRAW, GoldLedgerEntry
from gw2bot.profit import (
    DayProfit,
    DeliveryCost,
    DeliveryItem,
    DeliveryReport,
    ItemProfit,
    MarketPrice,
    MatchedTrade,
    OpenBuyOrder,
    OpenOrdersReport,
    ProfitReport,
    RealizedProfit,
    ReportWindow,
    TradePage,
    UnrealizedItemProfit,
    UnrealizedProfit,
)
from gw2bot.profit.api import ProfitApiError
from gw2bot.profit.service import (
    MissingProfitApiKey,
    ResolvedWindow,
    TradesReport,
)
from gw2bot.gw2.feast_stock import MAX_FEAST_COST_COPPER
from gw2bot.gw2.guild_members import TrialMemberReportEntry
from gw2bot.invites import PendingInvites
from gw2bot.roster import JOIN, KICK, LEAVE, ImportedMembershipEvent
from sqlalchemy.exc import SQLAlchemyError
from gw2bot.web.server import WebServer

from unittest.mock import AsyncMock, MagicMock, patch

GUILD_ID = 5678
CLIENT_SECRET = "client-secret-value"
SESSION_SECRET = "session-secret-value-0123456789abcdef"
SESSION_USER_ID = 1


def profit_report(
    days: int = 30,
    range_key: str = "30d",
    window_end: datetime = datetime(2026, 8, 21, 18, 30, tzinfo=UTC),
    rolling_days: int | None = None,
) -> ProfitReport:
    return ProfitReport(
        days=days,
        range_key=range_key,
        rolling_days=rolling_days,
        window_start=(
            window_end.replace(hour=0, minute=0) - timedelta(days=days - 1)
        ),
        window_end=window_end,
        buy_transaction_count=4,
        sell_transaction_count=2,
        realized=RealizedProfit(
            items={1: ItemProfit(2, 200, 340, 140, 86_400)},
            days={"2026-08-20": DayProfit(2, 200, 340, 140)},
            unmatched_buys={},
            total_cost=200,
            total_net_revenue=340,
            total_profit=140,
            total_matched_quantity=2,
        ),
        unrealized=UnrealizedProfit(
            items={(2, 300): UnrealizedItemProfit(1, 100, 255, 155, 300)},
            total_quantity=1,
            total_cost=100,
            total_projected_net_revenue=255,
            total_projected_profit=155,
        ),
        item_names={1: "Realized Item", 2: "Listed Item"},
        market_prices={1: MarketPrice(100, 200), 2: MarketPrice(240, 290)},
        # One date before the window and one inside it: the series the
        # trailing average is drawn from covers both.
        trailing_days={"2026-06-22": 90, "2026-08-20": 140},
        history_start=datetime(2026, 5, 1, tzinfo=UTC),
    )


def delivery_report() -> DeliveryReport:
    return DeliveryReport(
        coins=12_345,
        items=(DeliveryItem(3, 7),),
        item_names={3: "Delivered Item"},
        market_prices={3: MarketPrice(180, 240)},
        costs={3: DeliveryCost(7, 700)},
    )


def orders_report() -> OpenOrdersReport:
    return OpenOrdersReport(
        orders=(
            OpenBuyOrder(
                item_id=4,
                unit_price=70,
                quantity=10,
                order_count=2,
                placed_at=datetime(2026, 8, 21, 18, 30, tzinfo=UTC),
            ),
        ),
        available=True,
        excluded_items=frozenset({5}),
        market_prices={4: MarketPrice(80, 160)},
        item_names={4: "Ordered Item", 5: "Excluded Item"},
    )


def trades_report() -> TradesReport:
    sold = MatchedTrade(
        item_id=1,
        sell_transaction_id="sell-1",
        buy_transaction_id="buy-1",
        sold_at=datetime(2026, 8, 20, 9, 15, tzinfo=UTC),
        bought_at=datetime(2026, 8, 19, 9, 15, tzinfo=UTC),
        quantity=2,
        buy_price=100,
        sell_price=200,
        cost=200,
        net_revenue=340,
        profit=140,
        hold_seconds=86_400.0,
    )
    hidden = MatchedTrade(
        item_id=2,
        sell_transaction_id="sell-2",
        buy_transaction_id="",
        sold_at=datetime(2026, 8, 18, 6, 0, tzinfo=UTC),
        bought_at=datetime(2025, 7, 1, tzinfo=UTC),
        quantity=1,
        buy_price=50,
        sell_price=100,
        cost=50,
        net_revenue=85,
        profit=35,
        hold_seconds=3_600.0,
    )
    return TradesReport(
        page=TradePage(
            trades=(sold,),
            total=1,
            page=1,
            pages=1,
            size=10,
            quantity=2,
            cost=200,
            net_revenue=340,
            profit=140,
        ),
        hidden=(hidden,),
        item_names={1: "Realized Item", 2: "Hidden Item"},
        sort="sold",
        descending=True,
        search="",
    )


def member(display_name: str = "Kitty", *, officer: bool = False) -> object:
    roles = [SimpleNamespace(id=FOOD_PAGE_ROLE_ID)] if officer else []
    return SimpleNamespace(display_name=display_name, roles=roles)


def member_entry(
    user_id: int,
    username: str,
    *,
    commander: bool = False,
    nick: str | None = None,
    global_name: str | None = None,
) -> dict[str, object]:
    """One member as Discord's member list answers with it."""
    return {
        "user": {
            "id": str(user_id),
            "username": username,
            "global_name": global_name,
        },
        "nick": nick,
        "roles": [str(EVENT_CREATE_ROLE_ID)] if commander else [],
    }


def make_config() -> Config:
    return config_from_env(
        {
            "DISCORD_TOKEN": "discord-token",
            "DISCORD_COMMAND_GUILD_ID": str(GUILD_ID),
            "DISCORD_NOTIFICATION_CHANNEL_ID": "9012",
            "GW2_API_KEY": "gw2-key",
            "GW2_GUILD_ID": "guild-id",
            "WEB_ENABLED": "true",
            "WEB_BASE_URL": "http://localhost:8080",
            "DISCORD_OAUTH_CLIENT_ID": "client-id",
            "DISCORD_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
            "WEB_SESSION_SECRET": SESSION_SECRET,
        }
    )


def make_config_without_gw2() -> Config:
    values = {
        key: value
        for key, value in {
            "DISCORD_TOKEN": "discord-token",
            "DISCORD_COMMAND_GUILD_ID": str(GUILD_ID),
            "DISCORD_NOTIFICATION_CHANNEL_ID": "9012",
            "WEB_ENABLED": "true",
            "WEB_BASE_URL": "http://localhost:8080",
            "DISCORD_OAUTH_CLIENT_ID": "client-id",
            "DISCORD_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
            "WEB_SESSION_SECRET": SESSION_SECRET,
        }.items()
    }
    return config_from_env(values)


class FakeGuild:
    def __init__(self):
        self.members: dict[int, object] = {}
        self.fetch_member = AsyncMock(side_effect=not_found_error())
        self.roles: dict[int, SimpleNamespace] = {}

    def get_role(self, role_id: int) -> SimpleNamespace | None:
        return self.roles.get(role_id)

    def get_member(self, user_id: int) -> object | None:
        return self.members.get(user_id)


class FakeBot:
    def __init__(
        self,
        store: EventStore,
        guild: FakeGuild | None,
        raffle_store: RaffleStore | None = None,
    ):
        self.event_store = store
        self.event_timezone = ZoneInfo("UTC")
        self.raffle_store = raffle_store
        self.profit_service = SimpleNamespace(
            load_report=AsyncMock(return_value=profit_report()),
            load_delivery=AsyncMock(return_value=delivery_report()),
            load_open_orders=AsyncMock(return_value=orders_report()),
            resolve_report_window=AsyncMock(
                side_effect=lambda user_id, window: ResolvedWindow(
                    ReportWindow(days=30) if window is None else window,
                    window is not None,
                )
            ),
            set_order_exclusion=AsyncMock(return_value=True),
            set_item_exclusion=AsyncMock(return_value=True),
            load_trades=AsyncMock(return_value=trades_report()),
            set_trade_exclusion=AsyncMock(return_value=True),
        )
        self._guild = guild
        self.fetch_user = AsyncMock(side_effect=not_found_error())
        # The server's member list, which the events page reads over REST for
        # the commanders. Nobody holds the role unless a test says so.
        self.http = SimpleNamespace(get_members=AsyncMock(return_value=[]))
        # The roster page's pending-invite section needs the GW2 API, and the
        # bot answers for it the way every other optional feature does.
        self.gw2_api_enabled = True
        self.build_pending_invite_entries = AsyncMock(
            return_value=PendingInvites([], True)
        )
        self._config = make_config()

    def get_guild(self, guild_id: int) -> FakeGuild | None:
        assert guild_id == GUILD_ID
        return self._guild


@pytest.fixture
def store(tmp_path: Path):
    store = EventStore(str(tmp_path / "gw2bot.db"))
    yield store
    store.close()


@pytest.fixture
def raffle_store(tmp_path: Path):
    store = RaffleStore(str(tmp_path / "raffle.db"), "guild-id")
    yield store
    store.close()


@pytest.fixture
def guild() -> FakeGuild:
    guild = FakeGuild()
    # The holder of the default session cookie is a current guild member;
    # every request re-checks that, not just the sign-in.
    guild.members[SESSION_USER_ID] = member("Kitty")
    return guild


@pytest.fixture
def bot(
    store: EventStore,
    guild: FakeGuild,
    raffle_store: RaffleStore,
) -> FakeBot:
    return FakeBot(store, guild, raffle_store)


async def quiet_test_server(app: web.Application) -> TestServer:
    """A test server whose runner is built the way ``WebServer.start`` builds
    its own.

    aiohttp's access log prints whole request targets, so every query string -
    an OAuth code, a custom window's bounds - would reach the console through
    it. ``WebServer.start`` passes ``access_log=None`` for exactly that
    reason, but the test server builds its own runner and only its
    ``start_server`` forwards runner keywords, so it is started here rather
    than by the client. Without this the credential-leak assertions below
    would be reading the harness's log instead of the bot's.
    """
    test_server = TestServer(app)
    await test_server.start_server(access_log=None)
    return test_server


@pytest.fixture
def web_server(bot: FakeBot) -> WebServer:
    return WebServer(
        cast(Gw2Bot, bot),
        make_config(),
        cast(aiohttp.ClientSession, None),
    )


@pytest.fixture
async def client(web_server: WebServer):
    test_client = TestClient(await quiet_test_server(web_server.app))
    yield test_client
    await test_client.close()


def session_cookie(user_id: int = SESSION_USER_ID, name: str = "Kitty") -> str:
    return auth.sign_session(
        SESSION_SECRET,
        user_id,
        name,
        datetime.now(UTC) + timedelta(days=1),
    )


async def begin_login(
    client: TestClient,
    return_to: str | None = None,
) -> str:
    """Start the OAuth flow and return the state Discord would echo back."""
    response = await client.get(
        "/login",
        params={} if return_to is None else {"next": return_to},
        allow_redirects=False,
    )
    assert response.status == 302
    location = response.headers["Location"]
    assert location.startswith("https://discord.com/oauth2/authorize?")
    query = parse_qs(urlsplit(location).query)
    assert query["scope"] == ["identify"]
    assert query["prompt"] == ["none"]
    return query["state"][0]


def state_token(state_cookie: str) -> str:
    """Read the opaque state token out of a signed state cookie.

    The retry echoes back a fresh state, so a test that follows the retry needs
    the token that pairs with the new cookie rather than the original one.
    """
    payload_b64 = state_cookie.split(".")[0]
    padding = "=" * (-len(payload_b64) % 4)
    raw = base64.urlsafe_b64decode(payload_b64 + padding)
    return json.loads(raw)["state"]


class TestSiteRoot:
    async def test_root_redirects_to_the_calendar(
        self,
        client: TestClient,
    ) -> None:
        # The site is served from a path of the main domain now, so the
        # calendar has its own path and the root only points at it. The old
        # bookmarks of the subdomain root land here.
        response = await client.get("/", allow_redirects=False)

        assert response.status == 302
        assert response.headers["Location"] == "/calendar"

    async def test_root_redirect_needs_no_session(
        self,
        client: TestClient,
    ) -> None:
        # The redirect holds nothing about a member, and sending an unsigned
        # visitor to a sign-in page that then returns them to the redirect
        # only adds a hop; /calendar asks for the sign-in itself.
        response = await client.get("/", allow_redirects=False)

        assert response.status == 302


class TestMovedDashboards:
    @pytest.mark.parametrize("page", ["food", "roster", "gold"])
    async def test_the_old_address_redirects_under_admin(
        self,
        client: TestClient,
        page: str,
    ) -> None:
        # The role-gated dashboards answer under /admin now, and the old
        # bookmarks are sent on rather than turned away. The redirect holds
        # nothing about a member, so it needs no session; the page it points
        # at asks for the sign-in and the role itself.
        response = await client.get(f"/{page}", allow_redirects=False)

        assert response.status == 302
        assert response.headers["Location"] == f"/admin/{page}"
        assert response.headers["Cache-Control"] == "no-store, private"

    @pytest.mark.parametrize("page", ["food", "roster", "gold", "events"])
    async def test_a_sign_in_returns_to_the_admin_page(
        self,
        client: TestClient,
        page: str,
    ) -> None:
        response = await client.get(f"/admin/{page}")

        assert response.status == 401
        assert (
            f'href="/login?next=%2Fadmin%2F{page}"' in await response.text()
        )


class TestAuthGate:
    async def test_unauthenticated_page_shows_sign_in(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get("/calendar")

        assert response.status == 401
        assert "Sign in with Discord" in await response.text()

    async def test_unauthenticated_api_returns_json_401(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/api/events",
            params={"start": "0", "end": "60"},
        )

        assert response.status == 401
        assert await response.json() == {"error": "unauthorized"}

    async def test_valid_session_reaches_calendar_page(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/calendar",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        assert "Guild Events" in await response.text()

    async def test_logout_clears_session_cookie(
        self,
        client: TestClient,
    ) -> None:
        response = await client.post(
            "/logout",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        cleared = response.cookies[auth.SESSION_COOKIE]
        assert cleared.value == ""

    async def test_logout_rejects_get(self, client: TestClient) -> None:
        # A GET sign-out is a CSRF any third-party page could fire with an
        # <img> tag, so the route must not answer one.
        response = await client.get(
            "/logout",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 405
        assert auth.SESSION_COOKIE not in response.cookies

    @pytest.mark.parametrize(
        ("method", "path", "params"),
        [
            ("get", "/calendar", {}),
            ("get", "/api/me", {}),
            (
                "get",
                "/api/events",
                {
                    "start": str(
                        int(datetime(2027, 1, 1, tzinfo=UTC).timestamp())
                    ),
                    "end": str(
                        int(datetime(2027, 2, 1, tzinfo=UTC).timestamp())
                    ),
                },
            ),
        ],
    )
    async def test_member_responses_are_never_cached(
        self,
        client: TestClient,
        method: str,
        path: str,
        params: dict[str, str],
    ) -> None:
        # Every response is scoped to one signed-in member. The README puts a
        # reverse proxy in front of this, so a cacheable /api/me would hand one
        # member's name to the next visitor on the same edge.
        response = await getattr(client, method)(
            path,
            params=params,
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        assert "no-store" in response.headers["Cache-Control"]

    async def test_unauthenticated_responses_are_never_cached(
        self,
        client: TestClient,
    ) -> None:
        assert "no-store" in (
            await client.get("/calendar")
        ).headers["Cache-Control"]
        assert "no-store" in (
            await client.get("/login", allow_redirects=False)
        ).headers["Cache-Control"]

    async def test_departed_member_session_is_revoked(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        # The signature and expiry are still valid, but the holder has left
        # or been banned, so an unexpired cookie must not keep them in.
        guild.members.clear()

        response = await client.get(
            "/calendar",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert "Members only" in await response.text()
        assert response.cookies[auth.SESSION_COOKIE].value == ""

    async def test_departed_member_api_returns_json_403(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members.clear()

        response = await client.get(
            "/api/events",
            params={"start": "0", "end": "60"},
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert await response.json() == {"error": "forbidden"}

    async def test_membership_is_cached_between_requests(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        headers = {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}
        assert (await client.get("/calendar", headers=headers)).status == 200

        # Membership was cached on the first request, so a departure that
        # Discord has not yet been re-polled for does not cost a lookup.
        guild.members.clear()

        assert (await client.get("/calendar", headers=headers)).status == 200
        guild.fetch_member.assert_not_awaited()

    async def test_stale_membership_backs_off_while_discord_is_down(
        self,
        client: TestClient,
        guild: FakeGuild,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The bot runs without the members intent, so every membership check
        # that misses the cache is a fetch_member call against a rate-limited
        # endpoint. A failed lookup must still re-arm the cache entry, or a
        # Discord outage turns every single request into another one.
        monkeypatch.setattr(server_module, "MEMBERSHIP_CACHE_TTL_SECONDS", -1)
        headers = {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}
        assert (await client.get("/calendar", headers=headers)).status == 200
        assert guild.fetch_member.await_count == 0

        # Discord starts failing. The cached "yes" is already stale, so the
        # next request pays one lookup, gets nothing, and serves the stale
        # answer rather than signing the member out.
        guild.members.clear()
        guild.fetch_member.side_effect = forbidden_error(50001)

        assert (await client.get("/calendar", headers=headers)).status == 200
        assert guild.fetch_member.await_count == 1

        # The failure re-armed the entry for the backoff window, so further
        # requests ride the stale answer instead of hammering Discord.
        assert (await client.get("/calendar", headers=headers)).status == 200
        assert (await client.get("/calendar", headers=headers)).status == 200
        assert guild.fetch_member.await_count == 1

    async def test_unreachable_discord_does_not_lock_out_members(
        self,
        store: EventStore,
    ) -> None:
        # An unknown membership state is not evidence the user left, so an
        # outage must not sign every member out of a read-only calendar.
        server = WebServer(
            cast(Gw2Bot, FakeBot(store, None)),
            make_config(),
            cast(aiohttp.ClientSession, None),
        )
        test_client = TestClient(await quiet_test_server(server.app))
        try:
            response = await test_client.get(
                "/calendar",
                headers={
                    "Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"
                },
            )
        finally:
            await test_client.close()

        assert response.status == 200


class TestHealthCheck:
    async def test_a_signed_in_member_gets_the_version(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The default session holds no officer role: the sign-in alone is
        # enough to ask.
        monkeypatch.setattr(server_module, "__version__", "1.4.2")

        response = await client.get(
            "/healthz",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        assert await response.json() == {"status": "ok", "version": "1.4.2"}
        assert "no-store" in response.headers["Cache-Control"]

    async def test_a_sign_in_returns_to_the_health_check(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get("/healthz")

        assert response.status == 401
        assert 'href="/login?next=%2Fhealthz"' in await response.text()

    async def test_a_departed_member_is_turned_away(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members.clear()

        response = await client.get(
            "/healthz",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert "Members only" in await response.text()


class TestServerLifecycle:
    async def test_failed_bind_releases_the_runner(
        self,
        bot: FakeBot,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # setup() has already allocated the runner's server infrastructure by
        # the time the bind fails, and stop() keys off _runner, so the runner
        # has to be released here or it leaks for the life of the process.
        server = WebServer(
            cast(Gw2Bot, bot),
            make_config(),
            cast(aiohttp.ClientSession, None),
        )
        runner = MagicMock()
        runner.setup = AsyncMock()
        runner.cleanup = AsyncMock()
        site = MagicMock()
        site.start = AsyncMock(side_effect=OSError("address already in use"))
        monkeypatch.setattr(
            server_module.web,
            "AppRunner",
            MagicMock(return_value=runner),
        )
        monkeypatch.setattr(
            server_module.web,
            "TCPSite",
            MagicMock(return_value=site),
        )

        with pytest.raises(OSError):
            await server.start()

        runner.cleanup.assert_awaited_once()

        # stop() must stay a no-op rather than cleaning up an already-released
        # runner a second time.
        await server.stop()

        runner.cleanup.assert_awaited_once()


class TestOAuthCallback:
    async def test_rejects_mismatched_state(
        self,
        client: TestClient,
    ) -> None:
        await begin_login(client)

        response = await client.get(
            "/oauth/callback",
            params={"code": "the-code", "state": "wrong-state"},
            allow_redirects=False,
        )

        assert response.status == 403
        assert auth.SESSION_COOKIE not in response.cookies
        # Every terminal path clears the consumed state cookie, so a failed
        # attempt does not leave one behind for its full TTL.
        assert response.cookies[auth.STATE_COOKIE].value == ""

    async def test_rejects_missing_state_cookie(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/oauth/callback",
            params={"code": "the-code", "state": "any-state"},
            allow_redirects=False,
        )

        assert response.status == 403

    @pytest.mark.parametrize(
        "state",
        ["é", "стейт", "🙂", "état-mixed-ascii"],
    )
    async def test_rejects_non_ascii_state_without_erroring(
        self,
        client: TestClient,
        state: str,
    ) -> None:
        # The state is echoed straight out of the query string, so it can hold
        # any code point. hmac.compare_digest raises TypeError on a non-ASCII
        # str, which would surface as a 500 rather than a rejected sign-in.
        await begin_login(client)

        response = await client.get(
            "/oauth/callback",
            params={"code": "the-code", "state": state},
            allow_redirects=False,
        )

        assert response.status == 403
        assert auth.SESSION_COOKIE not in response.cookies

    async def test_member_login_sets_session_cookie(
        self,
        client: TestClient,
        guild: FakeGuild,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        return_target_secret = "return-target-secret"
        return_to = f"/profit?days=60&marker={return_target_secret}"
        monkeypatch.setattr(
            auth,
            "exchange_code",
            AsyncMock(return_value="the-access-token"),
        )
        monkeypatch.setattr(
            auth,
            "fetch_identity",
            AsyncMock(
                return_value=auth.DiscordIdentity(user_id=77, name="Kitty")
            ),
        )
        guild.fetch_member = AsyncMock(
            return_value=SimpleNamespace(display_name="Kitty")
        )

        with caplog.at_level("DEBUG"):
            state = await begin_login(client, return_to)
            response = await client.get(
                "/oauth/callback",
                params={"code": "secret-oauth-code", "state": state},
                allow_redirects=False,
            )

        assert response.status == 302
        assert response.headers["Location"] == return_to
        cookie = response.cookies[auth.SESSION_COOKIE]
        assert cookie["httponly"]
        assert cookie["samesite"] == "Lax"
        session = auth.verify_session(
            SESSION_SECRET,
            cookie.value,
            datetime.now(UTC),
        )
        assert session is not None
        assert session.user_id == 77
        # Credential-safe logging: no OAuth code or secret may reach logs.
        assert "secret-oauth-code" not in caplog.text
        assert "the-access-token" not in caplog.text
        assert CLIENT_SECRET not in caplog.text
        assert SESSION_SECRET not in caplog.text
        assert return_target_secret not in caplog.text

        me = await client.get("/api/me")
        assert me.status == 200
        assert await me.json() == {"name": "Kitty"}

    async def test_non_member_gets_members_only_page(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state = await begin_login(client)
        monkeypatch.setattr(
            auth,
            "exchange_code",
            AsyncMock(return_value="the-access-token"),
        )
        monkeypatch.setattr(
            auth,
            "fetch_identity",
            AsyncMock(
                return_value=auth.DiscordIdentity(user_id=88, name="Nope")
            ),
        )

        response = await client.get(
            "/oauth/callback",
            params={"code": "the-code", "state": state},
            allow_redirects=False,
        )

        assert response.status == 403
        assert "Members only" in await response.text()
        assert auth.SESSION_COOKIE not in response.cookies

    async def test_failed_token_exchange_returns_502(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state = await begin_login(client)
        monkeypatch.setattr(
            auth,
            "exchange_code",
            AsyncMock(side_effect=auth.OAuthExchangeError("status 400")),
        )

        response = await client.get(
            "/oauth/callback",
            params={"code": "the-code", "state": state},
            allow_redirects=False,
        )

        assert response.status == 502


class TestSilentAuthorizationRetry:
    async def test_consent_required_retries_with_a_visible_prompt(
        self,
        client: TestClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # A first-time user is refused by the silent (prompt=none) attempt;
        # the callback bounces them back to Discord with the prompt enabled.
        state = await begin_login(client, "/profit?days=60")

        with caplog.at_level("INFO"):
            response = await client.get(
                "/oauth/callback",
                params={"error": "consent_required", "state": state},
                allow_redirects=False,
            )

        assert response.status == 302
        location = response.headers["Location"]
        assert location.startswith("https://discord.com/oauth2/authorize?")
        query = parse_qs(urlsplit(location).query)
        assert "prompt" not in query
        # The retry rides a fresh, retry-marked state cookie.
        retry_cookie = response.cookies[auth.STATE_COOKIE].value
        assert auth.state_is_consent_retry(SESSION_SECRET, retry_cookie)
        assert auth.state_return_target(
            SESSION_SECRET,
            retry_cookie,
        ) == "/profit?days=60"
        assert query["state"] == [
            state_token(retry_cookie),
        ]
        assert "consent_required" in caplog.text

    async def test_retry_does_not_loop_a_second_time(
        self,
        client: TestClient,
    ) -> None:
        # Follow the retry through: a consent error carrying the retry-marked
        # state must end on the failure page, never another redirect.
        state = await begin_login(client)
        first = await client.get(
            "/oauth/callback",
            params={"error": "consent_required", "state": state},
            allow_redirects=False,
        )
        retry_cookie = first.cookies[auth.STATE_COOKIE].value

        second = await client.get(
            "/oauth/callback",
            params={
                "error": "consent_required",
                "state": state_token(retry_cookie),
            },
            allow_redirects=False,
        )

        assert second.status == 403
        assert "Sign-in failed" in await second.text()
        assert second.cookies[auth.STATE_COOKIE].value == ""

    async def test_access_denied_is_not_retried(
        self,
        client: TestClient,
    ) -> None:
        # Declining the consent screen is a deliberate choice, not something a
        # further prompt would fix.
        state = await begin_login(client)

        response = await client.get(
            "/oauth/callback",
            params={"error": "access_denied", "state": state},
            allow_redirects=False,
        )

        assert response.status == 403
        assert "Sign-in failed" in await response.text()

    async def test_error_without_a_valid_state_is_not_retried(
        self,
        client: TestClient,
    ) -> None:
        # A crafted error with no matching state cookie must not be able to
        # bounce a visitor onward to Discord.
        await begin_login(client)

        response = await client.get(
            "/oauth/callback",
            params={"error": "consent_required", "state": "wrong-state"},
            allow_redirects=False,
        )

        assert response.status == 403


class TestEventsApi:
    async def test_returns_entries_with_leader_name(
        self,
        client: TestClient,
        store: EventStore,
        guild: FakeGuild,
    ) -> None:
        guild.members[42] = SimpleNamespace(display_name="Leader Kitty")
        event = store.create_event(
            category=EventCategory.RAID,
            title="Weekly Raid",
            description="Bring snacks.",
            channel_id=1,
            leader_discord_id=42,
            start_time=datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )

        response = await client.get(
            "/api/events",
            params={
                "start": str(
                    int(datetime(2027, 1, 1, tzinfo=UTC).timestamp())
                ),
                "end": str(
                    int(datetime(2027, 2, 1, tzinfo=UTC).timestamp())
                ),
            },
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        payload = await response.json()
        assert len(payload["entries"]) == 1
        entry = payload["entries"][0]
        assert entry["title"] == "Weekly Raid"
        assert entry["leader_name"] == "Leader Kitty"
        assert entry["roles"] == [
            {"label": "Healers", "count": 0},
            {"label": "DPS", "count": 0},
            {"label": "Quickness", "count": 0},
            {"label": "Alacrity", "count": 0},
        ]
        # Snowflakes lose precision as JSON numbers, so raw Discord ids
        # must never be shipped.
        assert "leader_discord_id" not in entry

    async def test_failed_leader_lookup_is_not_cached(
        self,
        client: TestClient,
        store: EventStore,
        guild: FakeGuild,
    ) -> None:
        event = store.create_event(
            category=EventCategory.RAID,
            title="Weekly Raid",
            description="Bring snacks.",
            channel_id=1,
            leader_discord_id=42,
            start_time=datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )
        params = {
            "start": str(int(datetime(2027, 1, 1, tzinfo=UTC).timestamp())),
            "end": str(int(datetime(2027, 2, 1, tzinfo=UTC).timestamp())),
        }
        headers = {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

        # Discord cannot be reached for the leader, so the entry falls back
        # to "Unknown".
        first = await client.get("/api/events", params=params, headers=headers)
        assert first.status == 200
        payload = await first.json()
        assert payload["entries"][0]["leader_name"] == "Unknown"

        # Discord recovers. The failed lookup must not have been cached, or
        # the leader would stay "Unknown" for the whole cache TTL.
        guild.members[42] = SimpleNamespace(display_name="Leader Kitty")

        second = await client.get(
            "/api/events",
            params=params,
            headers=headers,
        )
        assert second.status == 200
        payload = await second.json()
        assert payload["entries"][0]["leader_name"] == "Leader Kitty"

    async def test_marks_only_the_readers_own_signups(
        self,
        client: TestClient,
        store: EventStore,
        guild: FakeGuild,
    ) -> None:
        other_reader = 99
        guild.members[other_reader] = member("Other Kitty")
        event = store.create_event(
            category=EventCategory.RAID,
            title="Weekly Raid",
            description="Bring snacks.",
            channel_id=1,
            leader_discord_id=42,
            start_time=datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
        )
        seated = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 16, 20, 0, tzinfo=UTC),
        )
        waitlisted = store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 23, 20, 0, tzinfo=UTC),
        )
        store.create_occurrence(
            event.event_id,
            datetime(2027, 1, 30, 20, 0, tzinfo=UTC),
        )
        store.add_signup(
            occurrence_id=seated.occurrence_id,
            discord_user_id=SESSION_USER_ID,
            role=EventRole.ALACRITY_HEAL,
            assigned_role=EventRole.ALACRITY_HEAL,
            flex_roles=(),
            waitlisted=False,
        )
        store.add_signup(
            occurrence_id=waitlisted.occurrence_id,
            discord_user_id=SESSION_USER_ID,
            role=EventRole.DPS,
            assigned_role=None,
            flex_roles=(),
            waitlisted=True,
        )
        params = {
            "start": str(int(datetime(2027, 1, 1, tzinfo=UTC).timestamp())),
            "end": str(int(datetime(2027, 2, 1, tzinfo=UTC).timestamp())),
        }

        mine = await client.get(
            "/api/events",
            params=params,
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )
        theirs = await client.get(
            "/api/events",
            params=params,
            headers={
                "Cookie": (
                    f"{auth.SESSION_COOKIE}="
                    f"{session_cookie(user_id=other_reader)}"
                )
            },
        )

        assert mine.status == 200
        assert [
            entry["viewer_signup"] for entry in (await mine.json())["entries"]
        ] == [
            {"role": "Alacrity Heal", "waitlisted": False, "automatic": False},
            {"role": None, "waitlisted": True, "automatic": False},
            None,
        ]
        # The same runs read for somebody on none of their rosters mark
        # nothing: one reader's signups are never shown to another.
        assert theirs.status == 200
        assert [
            entry["viewer_signup"] for entry in (await theirs.json())["entries"]
        ] == [None, None, None]

    async def test_marks_the_projections_an_automatic_sign_up_will_seat(
        self,
        client: TestClient,
        store: EventStore,
    ) -> None:
        anchor = datetime(2027, 1, 6, 20, 0, tzinfo=UTC)
        event = store.create_event(
            category=EventCategory.RAID,
            title="Weekly Raid",
            description="Bring snacks.",
            channel_id=1,
            leader_discord_id=42,
            start_time=anchor,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.WEEKLY,
            repeat_days=(2,),
        )
        store.create_occurrence(event.event_id, anchor)
        store.set_auto_signup(
            event.event_id,
            SESSION_USER_ID,
            AutoSignupChoice.YES,
            EventRole.QUICKNESS_DPS,
            (),
        )

        response = await client.get(
            "/api/events",
            params={
                "start": str(
                    int(datetime(2027, 1, 1, tzinfo=UTC).timestamp())
                ),
                "end": str(
                    int(datetime(2027, 1, 17, tzinfo=UTC).timestamp())
                ),
            },
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        assert [
            (entry["projected"], entry["viewer_signup"])
            for entry in (await response.json())["entries"]
        ] == [
            (False, None),
            (
                True,
                {
                    "role": "Quickness DPS",
                    "waitlisted": False,
                    "automatic": True,
                },
            ),
        ]

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"start": "abc", "end": "123"},
            {"start": "100", "end": "100"},
            {"start": "200", "end": "100"},
            {"start": "0", "end": str(90 * 24 * 60 * 60)},
        ],
    )
    async def test_rejects_invalid_ranges(
        self,
        client: TestClient,
        params: dict[str, str],
    ) -> None:
        response = await client.get(
            "/api/events",
            params=params,
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 400


class TestCalendarFilters:
    STRIKES = 1234567890123456789
    RAIDS = 1234567890123456790
    START = datetime(2027, 1, 1, tzinfo=UTC)

    @pytest.fixture(autouse=True)
    def groups(self, bot: FakeBot, guild: FakeGuild, store: EventStore):
        """Two pingable groups, each with a daily event."""
        guild.roles = {
            role_id: SimpleNamespace(id=role_id, name=name)
            for role_id, name in (
                (self.STRIKES, "[GW2] Strikes Ping"),
                (self.RAIDS, "[GW2] Raids Ping"),
                (3, "[GW2] Not Listed Ping"),
            )
        }
        bot._config = replace(
            bot._config,
            # The last one was deleted from the server.
            event_ping_role_ids=(self.STRIKES, self.RAIDS, 4),
        )
        for title, role_id in (("Strike", self.STRIKES), ("Raid", self.RAIDS)):
            start = self.START + timedelta(hours=20)
            event = store.create_event(
                category=EventCategory.RAID,
                title=title,
                description="",
                channel_id=1,
                leader_discord_id=42,
                start_time=start,
                duration_minutes=90,
                repeat_frequency=RepeatFrequency.DAILY,
                repeat_days=(),
                ping_role_ids=(role_id,),
            )
            occurrence = store.create_occurrence(event.event_id, start)
            if title == "Raid":
                store.add_signup(
                    occurrence_id=occurrence.occurrence_id,
                    discord_user_id=SESSION_USER_ID,
                    role=EventRole.DPS,
                    assigned_role=EventRole.DPS,
                    flex_roles=(),
                    waitlisted=False,
                )

    async def _get(
        self,
        client: TestClient,
        path: str,
        **params: str,
    ) -> aiohttp.ClientResponse:
        params.setdefault("start", str(int(self.START.timestamp())))
        return await client.get(
            path,
            params=params,
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

    async def _range(self, client: TestClient, **params: str) -> list[str]:
        end = self.START + timedelta(days=2)
        response = await self._get(
            client,
            "/api/events",
            end=str(int(end.timestamp())),
            **params,
        )
        assert response.status == 200
        return [entry["title"] for entry in (await response.json())["entries"]]

    async def test_both_reads_offer_the_pingable_groups(
        self,
        client: TestClient,
    ) -> None:
        end = str(int((self.START + timedelta(days=1)).timestamp()))
        for response in (
            await self._get(client, "/api/events", end=end),
            await self._get(client, "/api/events/list"),
        ):
            # In name order, without the prefix and suffix, and only the ones
            # /settings roles event_ping lists that still exist. The ids are
            # text because a JSON number cannot carry them exactly.
            assert (await response.json())["groups"] == [
                {"id": str(self.RAIDS), "name": "Raids"},
                {"id": str(self.STRIKES), "name": "Strikes"},
            ]

    async def test_groups_follow_the_setting_without_a_restart(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        bot._config = replace(bot._config, event_ping_role_ids=(self.RAIDS,))

        response = await self._get(client, "/api/events/list")

        assert [
            group["name"] for group in (await response.json())["groups"]
        ] == ["Raids"]

    async def test_range_is_filtered(self, client: TestClient) -> None:
        both = f"{self.STRIKES},{self.RAIDS}"

        assert len(await self._range(client)) == 4
        assert await self._range(client, groups=str(self.STRIKES)) == [
            "Strike",
            "Strike",
        ]
        assert len(await self._range(client, groups=both)) == 4
        assert await self._range(client, mine="1") == ["Raid"]
        assert (
            await self._range(client, mine="1", groups=str(self.STRIKES)) == []
        )

    async def test_list_pages_to_the_next_events(
        self,
        client: TestClient,
    ) -> None:
        first = await (await self._get(client, "/api/events/list")).json()
        second = await (
            await self._get(
                client,
                "/api/events/list",
                after=first["next"],
                loaded="50",
            )
        ).json()

        assert len(first["entries"]) == len(second["entries"]) == 50
        assert not first["reached_limit"]
        keys = [
            (entry["start_epoch"], entry["event_id"])
            for entry in first["entries"] + second["entries"]
        ]
        assert keys == sorted(set(keys))

    async def test_list_is_filtered(self, client: TestClient) -> None:
        response = await self._get(
            client,
            "/api/events/list",
            groups=str(self.STRIKES),
        )

        entries = (await response.json())["entries"]
        assert len(entries) == 50
        assert {entry["title"] for entry in entries} == {"Strike"}

    @pytest.mark.parametrize("groups", ["abc", "1,", "-1", "1," * 25 + "1"])
    async def test_rejects_malformed_groups(
        self,
        client: TestClient,
        groups: str,
    ) -> None:
        end = str(int((self.START + timedelta(days=1)).timestamp()))
        for response in (
            await self._get(client, "/api/events", end=end, groups=groups),
            await self._get(client, "/api/events/list", groups=groups),
        ):
            assert response.status == 400

    @pytest.mark.parametrize(
        "params",
        [
            {"start": "abc"},
            {"start": "9" * 30},
            {"start": str(int(datetime(9999, 6, 1, tzinfo=UTC).timestamp()))},
            {"loaded": "x"},
            {"loaded": "-1"},
            {"loaded": "1000"},
            {"after": "123"},
            {"after": "a.b"},
            # Before the list begins, and past where it ends.
            {"after": "0.1"},
            {"after": "99999999999.1"},
        ],
    )
    async def test_rejects_malformed_list_requests(
        self,
        client: TestClient,
        params: dict[str, str],
    ) -> None:
        response = await self._get(client, "/api/events/list", **params)

        assert response.status == 400

    async def test_list_needs_a_session(self, client: TestClient) -> None:
        response = await client.get("/api/events/list", params={"start": "0"})

        assert response.status == 401


class TestProfitPage:
    @staticmethod
    def _headers(user_id: int = SESSION_USER_ID) -> dict[str, str]:
        return {
            "Cookie": (
                f"{auth.SESSION_COOKIE}="
                f"{session_cookie(user_id=user_id)}"
            )
        }

    async def test_unauthenticated_page_shows_sign_in(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get("/profit")

        assert response.status == 401
        assert "Sign in with Discord" in await response.text()

    async def test_profit_sign_in_link_preserves_its_window(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get("/profit", params={"days": "60"})

        assert response.status == 401
        assert (
            'href="/login?next=%2Fprofit%3Fdays%3D60"'
            in await response.text()
        )

    async def test_login_rejects_an_external_return_target(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/login",
            params={"next": "https://evil.example/profit"},
            allow_redirects=False,
        )

        state_cookie = response.cookies[auth.STATE_COOKIE].value
        assert (
            auth.state_return_target(SESSION_SECRET, state_cookie)
            == "/calendar"
        )

    async def test_member_reaches_the_combined_profit_page(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get("/profit", headers=self._headers())

        assert response.status == 200
        page = await response.text()
        assert "Trading Post Profit" in page
        assert "Summary" in page
        assert "Your Picks" in page
        assert "Unrealized projected profit" not in page
        assert "Realized Profit by Item" in page
        assert "Realized Profit by Day" in page
        assert "Unrealized Profit" in page
        assert "Open Orders" in page
        assert "Unclaimed Trading Post" in page

    async def test_api_loads_only_the_signed_in_members_report(
        self,
        client: TestClient,
        bot: FakeBot,
        guild: FakeGuild,
    ) -> None:
        other_user_id = 202
        guild.members[other_user_id] = member("Other Kitty")
        bot.profit_service.load_report.return_value = profit_report(
            60, "custom", rolling_days=60
        )

        response = await client.get(
            "/api/profit",
            params={"days": "60"},
            headers=self._headers(other_user_id),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["days"] == 60
        # Sixty days is no button, so the page draws it in the date fields -
        # and is told the length, so a reload asks for the last sixty days
        # rather than for the dates they covered.
        assert payload["range"] == "custom"
        assert payload["rolling_days"] == 60
        assert payload["summary"]["profit"] == 140
        assert payload["summary"]["roi_percent"] == 70
        assert payload["window"] == {
            "start_date": "2026-06-23",
            "end_date": "2026-08-21",
            # The same two dates in whole epoch seconds, which is what the
            # page fills its date fields from.
            "start": 1_782_172_800,
            "end": 1_787_337_000,
            # A rolling window runs on to the present, so the trade list is
            # asked for with no far bound, the way the report was read.
            "closed": False,
        }
        assert payload["items"][0]["name"] == "Realized Item"
        assert payload["items"][0]["hold_seconds"] == 86_400
        assert payload["items"][0]["profit_share_percent"] == 100
        assert payload["picks"][0]["name"] == "Realized Item"
        assert payload["picks"][0]["profit"] == 70
        assert payload["days_table"][0]["date"] == "2026-08-20"
        # The trailing average is drawn from its own series, which reaches
        # behind the window so the average has a full week behind the
        # window's own first date.
        assert payload["trailing_days"] == [
            {"date": "2026-06-22", "profit": 90},
            {"date": "2026-08-20", "profit": 140},
        ]
        assert payload["unrealized"]["items"][0]["name"] == "Listed Item"
        # The member's own listing price, and what the market is asking.
        assert payload["unrealized"]["items"][0]["unit_price"] == 300
        assert payload["unrealized"]["items"][0]["sell_price"] == 290
        assert payload["unrealized"]["roi_percent"] == 155
        # Delivery and open orders are their own requests now, so the report
        # carries neither and does not wait on either.
        assert "delivery" not in payload
        assert "open_orders" not in payload
        assert payload["history_start_date"] == "2026-05-01"
        assert payload["max_days"] == 3650
        bot.profit_service.load_delivery.assert_not_awaited()
        bot.profit_service.load_open_orders.assert_not_awaited()
        bot.profit_service.resolve_report_window.assert_awaited_once_with(
            other_user_id,
            ReportWindow(days=60),
        )
        bot.profit_service.load_report.assert_awaited_once_with(
            other_user_id,
            ReportWindow(days=60),
            force=False,
        )

    async def test_a_refresh_request_bypasses_the_snapshot(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        response = await client.get(
            "/api/profit",
            params={"range": "30d", "refresh": "1"},
            headers=self._headers(),
        )

        assert response.status == 200
        bot.profit_service.load_report.assert_awaited_once_with(
            SESSION_USER_ID,
            ReportWindow(days=30),
            force=True,
        )

    async def test_the_price_beat_reads_orders_without_forcing(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        await client.get("/api/profit/orders", headers=self._headers())
        await client.get(
            "/api/profit/orders",
            params={"refresh": "1"},
            headers=self._headers(),
        )

        assert [
            call.kwargs["force"]
            for call in bot.profit_service.load_open_orders.await_args_list
        ] == [False, True]

    async def test_delivery_is_served_without_the_history(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        response = await client.get(
            "/api/profit/delivery",
            headers=self._headers(),
        )

        assert response.status == 200
        assert await response.json() == {
            "coins": 12_345,
            "items": [
                {
                    "item_id": 3,
                    "name": "Delivered Item",
                    "quantity": 7,
                    "costed_quantity": 7,
                    "unit_price": 100,
                    "cost": 700,
                    "buy_price": 180,
                    "sell_price": 240,
                    # 7 x 240 = 1680 gross, less 84 listing and 168 exchange.
                    "projected_sale": 1_428,
                    "projected_profit": 728,
                    "roi_percent": 104,
                }
            ],
        }
        bot.profit_service.load_delivery.assert_awaited_once_with(
            SESSION_USER_ID,
            force=False,
        )
        bot.profit_service.load_report.assert_not_awaited()

    async def test_open_orders_are_served_without_the_history(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        response = await client.get(
            "/api/profit/orders",
            headers=self._headers(),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["available"] is True
        assert payload["orders"] == [
            {
                "item_id": 4,
                "name": "Ordered Item",
                "quantity": 10,
                "order_count": 2,
                "unit_price": 70,
                "cost": 700,
                "buy_price": 80,
                "sell_price": 160,
                "net_revenue": 1_360,
                "profit": 66,
                "total_profit": 660,
                "roi_percent": pytest.approx(94.285, rel=1e-3),
                "has_order": True,
            }
        ]
        assert payload["excluded"] == [
            {
                "item_id": 5,
                "name": "Excluded Item",
                "quantity": 0,
                "order_count": 0,
                "unit_price": None,
                "cost": 0,
                "buy_price": None,
                "sell_price": None,
                "net_revenue": None,
                "profit": None,
                "total_profit": None,
                "roi_percent": None,
                "has_order": False,
            }
        ]
        bot.profit_service.load_open_orders.assert_awaited_once_with(
            SESSION_USER_ID,
            force=False,
        )
        bot.profit_service.load_report.assert_not_awaited()

    @pytest.mark.parametrize(
        "path", ["/api/profit/delivery", "/api/profit/orders"]
    )
    async def test_a_section_prompts_for_a_missing_key(
        self,
        client: TestClient,
        bot: FakeBot,
        path: str,
    ) -> None:
        bot.profit_service.load_delivery.side_effect = MissingProfitApiKey
        bot.profit_service.load_open_orders.side_effect = MissingProfitApiKey

        response = await client.get(path, headers=self._headers())

        assert response.status == 409
        assert await response.json() == {"error": "api_key_missing"}

    @pytest.mark.parametrize(
        "path", ["/api/profit/delivery", "/api/profit/orders"]
    )
    async def test_a_section_failure_hides_its_upstream_detail(
        self,
        client: TestClient,
        bot: FakeBot,
        caplog: pytest.LogCaptureFixture,
        path: str,
    ) -> None:
        secret = "section-response-secret"
        bot.profit_service.load_delivery.side_effect = ProfitApiError(secret)
        bot.profit_service.load_open_orders.side_effect = ProfitApiError(
            secret
        )

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            response = await client.get(path, headers=self._headers())
        body = await response.text()

        assert response.status == 502
        assert secret not in caplog.text
        assert secret not in body

    @pytest.mark.parametrize(
        "path", ["/api/profit/delivery", "/api/profit/orders"]
    )
    async def test_a_section_needs_a_session(
        self,
        client: TestClient,
        bot: FakeBot,
        path: str,
    ) -> None:
        response = await client.get(path)

        assert response.status == 401
        bot.profit_service.load_delivery.assert_not_awaited()
        bot.profit_service.load_open_orders.assert_not_awaited()

    async def test_api_without_a_window_serves_the_remembered_one(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        remembered = ReportWindow(days=14)
        bot.profit_service.resolve_report_window.side_effect = None
        bot.profit_service.resolve_report_window.return_value = ResolvedWindow(
            remembered, True
        )
        bot.profit_service.load_report.return_value = profit_report(
            14, "custom"
        )

        response = await client.get("/api/profit", headers=self._headers())

        assert response.status == 200
        payload = await response.json()
        assert payload["days"] == 14
        assert payload["remembered_window"] is True
        bot.profit_service.resolve_report_window.assert_awaited_once_with(
            SESSION_USER_ID,
            None,
        )
        bot.profit_service.load_report.assert_awaited_once_with(
            SESSION_USER_ID,
            remembered,
            force=False,
        )

    @pytest.mark.parametrize(
        ("range_key", "days"), [("24h", 1), ("7d", 7), ("30d", 30)]
    )
    async def test_each_preset_asks_for_its_own_run_of_days(
        self,
        client: TestClient,
        bot: FakeBot,
        range_key: str,
        days: int,
    ) -> None:
        response = await client.get(
            "/api/profit",
            params={"range": range_key},
            headers=self._headers(),
        )

        assert response.status == 200
        bot.profit_service.load_report.assert_awaited_once_with(
            SESSION_USER_ID,
            ReportWindow(days=days),
            force=False,
        )

    async def test_a_picked_pair_of_dates_is_sent_as_the_window_it_names(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        since = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())
        until = int(
            datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC).timestamp()
        )
        bot.profit_service.load_report.return_value = profit_report(
            30,
            "custom",
            datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC),
        )

        response = await client.get(
            "/api/profit",
            params={
                "range": "custom",
                "start": str(since),
                "end": str(until),
            },
            headers=self._headers(),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "custom"
        assert payload["window"]["start_date"] == "2026-06-01"
        assert payload["window"]["end_date"] == "2026-06-30"
        bot.profit_service.load_report.assert_awaited_once_with(
            SESSION_USER_ID,
            ReportWindow(days=30, start=since, end=until),
            force=False,
        )

    async def test_a_remembered_length_is_served_as_a_length(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        # A page opening with no window at all is the path a member takes
        # from a browser that has never seen their choice. Sixty days lights
        # no button, so it is drawn in the date fields - and the length comes
        # with it, or the next visit would ask for those dates instead.
        remembered = ReportWindow(days=60)
        bot.profit_service.resolve_report_window.side_effect = None
        bot.profit_service.resolve_report_window.return_value = ResolvedWindow(
            remembered, True
        )
        bot.profit_service.load_report.return_value = profit_report(
            60, "custom", rolling_days=60
        )

        response = await client.get("/api/profit", headers=self._headers())

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "custom"
        assert payload["rolling_days"] == 60

    @pytest.mark.parametrize(
        "params",
        [
            pytest.param({"range": "90d"}, id="unknown-preset"),
            pytest.param({"range": "custom"}, id="no-bounds"),
            pytest.param({"range": "custom", "start": "100"}, id="one-bound"),
            pytest.param(
                {"range": "custom", "start": "abc", "end": "200"},
                id="unreadable",
            ),
            pytest.param(
                {"range": "custom", "start": "100.5", "end": "200"},
                id="fractional",
            ),
            pytest.param(
                {"range": "custom", "start": "400", "end": "200"},
                id="backwards",
            ),
            pytest.param(
                {"range": "custom", "start": "200", "end": "200"},
                id="empty",
            ),
        ],
    )
    async def test_rejects_a_window_it_cannot_report_on(
        self,
        client: TestClient,
        bot: FakeBot,
        params: dict[str, str],
    ) -> None:
        response = await client.get(
            "/api/profit",
            params=params,
            headers=self._headers(),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}
        bot.profit_service.load_report.assert_not_awaited()

    async def test_rejects_a_pair_of_dates_wider_than_the_report_reaches(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        now = int(datetime.now(UTC).timestamp())

        response = await client.get(
            "/api/profit",
            params={
                "range": "custom",
                "start": str(now - 3651 * 86400),
                "end": str(now),
            },
            headers=self._headers(),
        )

        assert response.status == 400
        bot.profit_service.load_report.assert_not_awaited()

    async def test_a_pair_of_dates_opening_after_the_present_is_refused(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        now = int(datetime.now(UTC).timestamp())

        response = await client.get(
            "/api/profit",
            params={
                "range": "custom",
                "start": str(now + 86400),
                "end": str(now + 3 * 86400),
            },
            headers=self._headers(),
        )

        assert response.status == 400
        bot.profit_service.load_report.assert_not_awaited()

    @pytest.mark.parametrize("days", ["0", "3651", "abc", "1.5"])
    async def test_api_rejects_invalid_days_without_loading_data(
        self,
        client: TestClient,
        bot: FakeBot,
        days: str,
    ) -> None:
        response = await client.get(
            "/api/profit",
            params={"days": days},
            headers=self._headers(),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid days"}
        bot.profit_service.load_report.assert_not_awaited()

    async def test_api_prompts_only_the_member_whose_key_is_missing(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        bot.profit_service.load_report.side_effect = MissingProfitApiKey

        response = await client.get(
            "/api/profit",
            headers=self._headers(),
        )

        assert response.status == 409
        assert await response.json() == {"error": "api_key_missing"}

    async def test_upstream_failure_does_not_log_or_return_secret_content(
        self,
        client: TestClient,
        bot: FakeBot,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret = "profit-response-secret"
        bot.profit_service.load_report.side_effect = ProfitApiError(secret)

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            response = await client.get(
                "/api/profit",
                headers=self._headers(),
            )
        body = await response.text()

        assert response.status == 502
        assert secret not in caplog.text
        assert secret not in body


    @pytest.mark.parametrize(
        ("path", "loader", "scope"),
        [
            ("/api/profit", "load_report", "report"),
            ("/api/profit/delivery", "load_delivery", "section"),
            ("/api/profit/orders", "load_open_orders", "section"),
            ("/api/profit/trades?since=100", "load_trades", "trades"),
        ],
    )
    @pytest.mark.parametrize(
        ("error_type", "status", "expected_error"),
        [
            (MissingProfitApiKey, 409, "api_key_missing"),
            (ProfitApiError, 502, "upstream unavailable"),
            (aiohttp.ClientError, 502, "upstream unavailable"),
            (TimeoutError, 502, "upstream unavailable"),
            (SQLAlchemyError, 500, None),
            (ValueError, 500, None),
        ],
    )
    async def test_profit_read_routes_keep_their_error_contracts(
        self,
        client: TestClient,
        bot: FakeBot,
        caplog: pytest.LogCaptureFixture,
        path: str,
        loader: str,
        scope: str,
        error_type: type[Exception],
        status: int,
        expected_error: str | None,
    ) -> None:
        private_payload = "private-profit-error-payload"
        getattr(bot.profit_service, loader).side_effect = error_type(private_payload)

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            response = await client.get(path, headers=self._headers())

        assert response.status == status
        assert await response.json() == {
            "error": expected_error or f"{scope} unavailable"
        }
        assert response.headers["Cache-Control"] == "no-store, private"
        assert private_payload not in await response.text()
        assert private_payload not in caplog.text


@pytest.mark.parametrize(
    ("path", "stored"),
    [
        ("/api/profit/exclusions", "set_order_exclusion"),
        ("/api/profit/item-exclusions", "set_item_exclusion"),
    ],
    ids=("open-orders", "realized-items"),
)
class TestProfitExclusionRoutes:
    """Hiding a row, in either of the two tables that offer it.

    Open Orders and Realized Profit by Item share one handler and differ only
    in the stored set a change lands in, so every case below is run against
    both routes rather than written twice.
    """

    @staticmethod
    def _headers(user_id: int = SESSION_USER_ID) -> dict[str, str]:
        return TestProfitPage._headers(user_id)

    @staticmethod
    def _other(bot: FakeBot, stored: str) -> AsyncMock:
        """The stored set this route must leave alone."""
        return getattr(
            bot.profit_service,
            "set_order_exclusion"
            if stored == "set_item_exclusion"
            else "set_item_exclusion",
        )

    async def test_exclusion_is_stored_for_the_signed_in_member_only(
        self,
        client: TestClient,
        bot: FakeBot,
        guild: FakeGuild,
        path: str,
        stored: str,
    ) -> None:
        other_user_id = 202
        guild.members[other_user_id] = member("Other Kitty")

        response = await client.post(
            path,
            json={"item_id": 4, "excluded": True},
            headers=self._headers(other_user_id),
        )

        assert response.status == 200
        assert await response.json() == {
            "item_id": 4,
            "excluded": True,
            "changed": True,
        }
        getattr(bot.profit_service, stored).assert_awaited_once_with(
            other_user_id,
            4,
            True,
        )
        # The two tables are hidden from independently, so a change to one
        # never reaches the other's stored set.
        assert not self._other(bot, stored).await_count

    async def test_exclusion_needs_a_session(
        self,
        client: TestClient,
        bot: FakeBot,
        path: str,
        stored: str,
    ) -> None:
        response = await client.post(
            path,
            json={"item_id": 4, "excluded": True},
        )

        assert response.status == 401
        getattr(bot.profit_service, stored).assert_not_awaited()

    @pytest.mark.parametrize(
        "body",
        [
            {"item_id": 4},
            {"excluded": True},
            {"item_id": 0, "excluded": True},
            {"item_id": -3, "excluded": True},
            {"item_id": "4", "excluded": True},
            {"item_id": True, "excluded": True},
            {"item_id": 4, "excluded": "yes"},
            [],
        ],
        ids=(
            "no-excluded",
            "no-item",
            "zero-item",
            "negative-item",
            "string-item",
            "boolean-item",
            "string-excluded",
            "not-an-object",
        ),
    )
    async def test_exclusion_rejects_an_unusable_body_without_storing(
        self,
        client: TestClient,
        bot: FakeBot,
        body: object,
        path: str,
        stored: str,
    ) -> None:
        response = await client.post(
            path,
            json=body,
            headers=self._headers(),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid request"}
        getattr(bot.profit_service, stored).assert_not_awaited()

    async def test_exclusion_rejects_a_body_that_is_not_json(
        self,
        client: TestClient,
        bot: FakeBot,
        path: str,
        stored: str,
    ) -> None:
        response = await client.post(
            path,
            data="item_id=4",
            headers=self._headers(),
        )

        assert response.status == 400
        getattr(bot.profit_service, stored).assert_not_awaited()

    async def test_exclusion_failure_reports_without_its_error_text(
        self,
        client: TestClient,
        bot: FakeBot,
        caplog: pytest.LogCaptureFixture,
        path: str,
        stored: str,
    ) -> None:
        secret = "exclusion-failure-secret"
        getattr(bot.profit_service, stored).side_effect = SQLAlchemyError(
            secret
        )

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            response = await client.post(
                path,
                json={"item_id": 4, "excluded": False},
                headers=self._headers(),
            )
        body = await response.text()

        assert response.status == 500
        assert secret not in caplog.text
        assert secret not in body


class TestProfitTradesApi:
    """The matched trade list: one page at a time, in the order asked for."""

    SINCE = datetime(2026, 8, 14, tzinfo=UTC)
    UNTIL = datetime(2026, 8, 20, 23, 59, 59, tzinfo=UTC)

    @staticmethod
    def _headers(user_id: int = SESSION_USER_ID) -> dict[str, str]:
        return TestProfitPage._headers(user_id)

    async def test_a_page_is_served_between_the_bounds_named(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        since = int(self.SINCE.timestamp())
        until = int(self.UNTIL.timestamp())

        response = await client.get(
            f"/api/profit/trades?since={since}&until={until}&page=2&size=25"
            "&sort=profit&direction=ascending&search=%20Ecto%20",
            headers=self._headers(),
        )

        assert response.status == 200
        bot.profit_service.load_trades.assert_awaited_once_with(
            SESSION_USER_ID,
            self.SINCE,
            self.UNTIL,
            page=2,
            size=25,
            sort="profit",
            descending=False,
            # Trimmed, the way the page trims it before asking.
            search="Ecto",
        )
        # The bounds are the report's own, so nothing about a window is read
        # or remembered here.
        bot.profit_service.resolve_report_window.assert_not_awaited()
        assert await response.json() == {
            "trades": [
                {
                    "item_id": 1,
                    "name": "Realized Item",
                    "sell_transaction_id": "sell-1",
                    "buy_transaction_id": "buy-1",
                    "bought_at": "2026-08-19T09:15:00+00:00",
                    "sold_at": "2026-08-20T09:15:00+00:00",
                    "units": 2,
                    "buy_price": 100,
                    "sell_price": 200,
                    "cost": 200,
                    "net_revenue": 340,
                    "profit": 140,
                    "roi_percent": 70.0,
                    "hold_seconds": 86_400.0,
                }
            ],
            "page": 1,
            "pages": 1,
            "size": 10,
            "total": 1,
            "totals": {
                "units": 2,
                "cost": 200,
                "net_revenue": 340,
                "profit": 140,
                "roi_percent": 70.0,
            },
            "sort": "sold",
            "direction": "descending",
            "search": "",
            "hidden": [
                {
                    "item_id": 2,
                    "name": "Hidden Item",
                    "sell_transaction_id": "sell-2",
                    # The averaged lot long-held stock collapses into is no
                    # one purchase, and is hidden by the sale alone.
                    "buy_transaction_id": "",
                    "bought_at": "2025-07-01T00:00:00+00:00",
                    "sold_at": "2026-08-18T06:00:00+00:00",
                    "units": 1,
                    "buy_price": 50,
                    "sell_price": 100,
                    "cost": 50,
                    "net_revenue": 85,
                    "profit": 35,
                    "roi_percent": 70.0,
                    "hold_seconds": 3_600.0,
                }
            ],
        }

    async def test_a_window_running_to_the_present_names_no_far_bound(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        response = await client.get(
            f"/api/profit/trades?since={int(self.SINCE.timestamp())}",
            headers=self._headers(),
        )

        assert response.status == 200
        bot.profit_service.load_trades.assert_awaited_once_with(
            SESSION_USER_ID,
            self.SINCE,
            None,
            page=1,
            size=10,
            sort="sold",
            descending=True,
            search="",
        )

    async def test_the_report_names_the_bounds_its_trades_are_asked_by(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        bot.profit_service.load_report.return_value = replace(
            profit_report(), window_closed=True
        )

        response = await client.get(
            "/api/profit?range=30d",
            headers=self._headers(),
        )

        window = (await response.json())["window"]
        assert window["closed"] is True
        assert window["start"] == int(
            profit_report().window_start.timestamp()
        )

    @pytest.mark.parametrize(
        "query",
        [
            "",
            "since=yesterday",
            "since=-1",
            f"since={10**12}",
            "since=100&until=100",
            "since=100&until=99",
            "since=100&until=soon",
            f"since=100&until={10**12}",
            "since=100&page=0",
            "since=100&page=two",
            "since=100&size=0",
            "since=100&size=91",
            "since=100&sort=name",
            "since=100&direction=sideways",
            "since=100&search=" + "x" * 101,
        ],
        ids=(
            "no-bounds",
            "since-text",
            "since-before-the-epoch",
            "since-past-any-date",
            "empty-span",
            "until-before-since",
            "until-text",
            "until-past-any-date",
            "page-zero",
            "page-text",
            "size-zero",
            "size-past-the-limit",
            "unknown-sort",
            "unknown-direction",
            "search-too-long",
        ),
    )
    async def test_an_unusable_request_is_refused_before_any_read(
        self,
        client: TestClient,
        bot: FakeBot,
        query: str,
    ) -> None:
        response = await client.get(
            f"/api/profit/trades?{query}",
            headers=self._headers(),
        )

        assert response.status == 400
        bot.profit_service.load_trades.assert_not_awaited()

    async def test_trades_need_a_session(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        response = await client.get("/api/profit/trades")

        assert response.status == 401
        bot.profit_service.load_trades.assert_not_awaited()

    async def test_a_member_without_a_key_is_told_so(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        bot.profit_service.load_trades.side_effect = MissingProfitApiKey()

        response = await client.get(
            "/api/profit/trades?since=100",
            headers=self._headers(),
        )

        assert response.status == 409
        assert await response.json() == {"error": "api_key_missing"}

    async def test_a_failure_reports_without_its_error_text(
        self,
        client: TestClient,
        bot: FakeBot,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret = "trades-failure-secret"
        bot.profit_service.load_trades.side_effect = SQLAlchemyError(secret)

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            response = await client.get(
                "/api/profit/trades?since=100",
                headers=self._headers(),
            )
        body = await response.text()

        assert response.status == 500
        assert secret not in caplog.text
        assert secret not in body


class TestProfitTradeExclusionRoute:
    """Hiding one matched trade, named by the sale and purchase it paired."""

    @staticmethod
    def _headers(user_id: int = SESSION_USER_ID) -> dict[str, str]:
        return TestProfitPage._headers(user_id)

    async def test_a_trade_is_hidden_for_the_signed_in_member_only(
        self,
        client: TestClient,
        bot: FakeBot,
        guild: FakeGuild,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        other_user_id = 202
        guild.members[other_user_id] = member("Other Kitty")

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            response = await client.post(
                "/api/profit/trade-exclusions",
                json={
                    "sell_transaction_id": "sale-4417",
                    "buy_transaction_id": "purchase-2093",
                    "excluded": True,
                },
                headers=self._headers(other_user_id),
            )

        assert response.status == 200
        assert await response.json() == {"excluded": True, "changed": True}
        bot.profit_service.set_trade_exclusion.assert_awaited_once_with(
            other_user_id, "sale-4417", "purchase-2093", True
        )
        # Hiding a trade is not hiding its item.
        bot.profit_service.set_item_exclusion.assert_not_awaited()
        # The ids are what the member sent, so the trace carries the outcome
        # and nothing of them.
        assert "Stored profit trade exclusion;" in caplog.text
        assert "sale-4417" not in caplog.text
        assert "purchase-2093" not in caplog.text

    async def test_a_trade_from_the_averaged_lot_is_named_by_its_sale(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        response = await client.post(
            "/api/profit/trade-exclusions",
            json={
                "sell_transaction_id": "sale-4417",
                "buy_transaction_id": "",
                "excluded": False,
            },
            headers=self._headers(),
        )

        assert response.status == 200
        bot.profit_service.set_trade_exclusion.assert_awaited_once_with(
            SESSION_USER_ID, "sale-4417", "", False
        )

    async def test_hiding_a_trade_needs_a_session(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        response = await client.post(
            "/api/profit/trade-exclusions",
            json={
                "sell_transaction_id": "sale-4417",
                "buy_transaction_id": "purchase-2093",
                "excluded": True,
            },
        )

        assert response.status == 401
        bot.profit_service.set_trade_exclusion.assert_not_awaited()

    @pytest.mark.parametrize(
        "body",
        [
            {"buy_transaction_id": "b", "excluded": True},
            {"sell_transaction_id": "", "buy_transaction_id": "b",
             "excluded": True},
            {"sell_transaction_id": "s", "excluded": True},
            {"sell_transaction_id": 4417, "buy_transaction_id": "b",
             "excluded": True},
            {"sell_transaction_id": "s", "buy_transaction_id": None,
             "excluded": True},
            {"sell_transaction_id": "s" * 129, "buy_transaction_id": "b",
             "excluded": True},
            {"sell_transaction_id": "s", "buy_transaction_id": "b" * 129,
             "excluded": True},
            {"sell_transaction_id": "s", "buy_transaction_id": "b",
             "excluded": "yes"},
            [],
        ],
        ids=(
            "no-sale",
            "empty-sale",
            "no-purchase",
            "numeric-sale",
            "null-purchase",
            "sale-too-long",
            "purchase-too-long",
            "string-excluded",
            "not-an-object",
        ),
    )
    async def test_an_unusable_body_is_refused_without_storing(
        self,
        client: TestClient,
        bot: FakeBot,
        body: object,
    ) -> None:
        response = await client.post(
            "/api/profit/trade-exclusions",
            json=body,
            headers=self._headers(),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid request"}
        bot.profit_service.set_trade_exclusion.assert_not_awaited()

    async def test_a_body_that_is_not_json_is_refused(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        response = await client.post(
            "/api/profit/trade-exclusions",
            data="sell_transaction_id=4417",
            headers=self._headers(),
        )

        assert response.status == 400
        bot.profit_service.set_trade_exclusion.assert_not_awaited()

    async def test_a_failure_reports_without_its_error_text(
        self,
        client: TestClient,
        bot: FakeBot,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret = "trade-exclusion-failure-secret"
        bot.profit_service.set_trade_exclusion.side_effect = SQLAlchemyError(
            secret
        )

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            response = await client.post(
                "/api/profit/trade-exclusions",
                json={
                    "sell_transaction_id": "sale-4417",
                    "buy_transaction_id": "purchase-2093",
                    "excluded": True,
                },
                headers=self._headers(),
            )
        body = await response.text()

        assert response.status == 500
        assert secret not in caplog.text
        assert secret not in body


class TestFoodPageGate:
    async def test_unauthenticated_page_shows_sign_in(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get("/admin/food")

        assert response.status == 401
        assert "Sign in with Discord" in await response.text()

    async def test_member_without_role_gets_officers_only(
        self,
        client: TestClient,
    ) -> None:
        # The default session member is a plain guild member with no roles, so
        # the officer-gated dashboard must turn them away.
        response = await client.get(
            "/admin/food",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert "Officers only" in await response.text()

    async def test_officer_reaches_food_page(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)

        response = await client.get(
            "/admin/food",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        assert "Feast Usage" in await response.text()

    async def test_officer_role_is_cached_between_requests(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        # Neither membership nor the role is in the gateway cache, so the first
        # request fetches for each check; both answers are then cached, so a
        # second request costs no further lookups.
        guild.members.clear()
        guild.fetch_member = AsyncMock(return_value=member(officer=True))
        headers = {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

        assert (await client.get("/admin/food", headers=headers)).status == 200
        assert guild.fetch_member.await_count == 2

        assert (await client.get("/admin/food", headers=headers)).status == 200
        assert guild.fetch_member.await_count == 2

    async def test_unreachable_discord_returns_503(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        # An unknown role state is not evidence the member lacks the role, so
        # the page reports a temporary outage rather than a hard denial.
        guild.members.clear()
        guild.fetch_member = AsyncMock(side_effect=forbidden_error(50001))

        response = await client.get(
            "/admin/food",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 503


DAY_SECONDS = 24 * 60 * 60


class TestFoodApi:
    def _officer_headers(self, guild: FakeGuild) -> dict[str, str]:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)
        return {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

    async def test_member_without_role_is_forbidden(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/api/food",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert await response.json() == {"error": "forbidden"}

    async def test_rejects_unknown_range(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.get(
            "/api/food",
            params={"range": "90d"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}

    async def test_returns_points_and_removals_for_each_feast(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        # Three counts inside the 24h window: 50 -> 44 -> 40, i.e. two drops.
        raffle_store.record_feast_counts({1078: 50}, now - 3000)
        raffle_store.record_feast_counts({1078: 44}, now - 2000)
        raffle_store.record_feast_counts({1078: 40}, now - 1000)

        response = await client.get(
            "/api/food",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "24h"
        # All four tracked feasts appear, keyed by their guild storage id.
        assert [feast["id"] for feast in payload["feasts"]] == [
            1078,
            1089,
            1102,
            1112,
        ]
        tracked = payload["feasts"][0]
        assert tracked["name"] == "Bowl of Fruit Salad with Mint Garnish"
        assert [point["count"] for point in tracked["points"]] == [50, 44, 40]
        # Removals are newest first, each carrying the drop and what was left.
        assert [
            (removal["amount"], removal["remaining"])
            for removal in tracked["removals"]
        ] == [(4, 40), (6, 44)]
        # A feast with no records still appears with empty series.
        assert payload["feasts"][1]["points"] == []
        assert payload["feasts"][1]["removals"] == []

    async def test_serves_a_day_per_window_day_with_rolling_averages(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        # Ten feasts used on each of three days inside a 7d window. The
        # rolling average is a trailing mean over seven days, so by the third
        # it covers three busy days and four silent ones.
        now = time.time()
        raffle_store.record_feast_counts({1078: 100}, now - 3 * DAY_SECONDS)
        for index, day in enumerate((2, 1, 0)):
            raffle_store.record_feast_counts(
                {1078: 90 - index * 10}, now - day * DAY_SECONDS
            )

        response = await client.get(
            "/api/food",
            params={"range": "7d"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        tracked = (await response.json())["feasts"][0]
        days = tracked["days"]
        # One entry per UTC day the window touches, oldest first, quiet days
        # included so an average cannot step over them.
        assert len(days) in (8, 9)
        assert days == sorted(days, key=lambda day: day["t"])
        assert sum(day["used"] for day in days) == 30
        assert days[-1]["used_avg"] == pytest.approx(30 / 7)
        # The stock was there before anything was bought at a recorded price,
        # so the feasts used from it cost nothing.
        assert [day["cost"] for day in days] == [0] * len(days)
        assert "unit_cost" not in days[0]
        # A feast with no records still carries the whole grid, as zeroes.
        assert len((await response.json())["feasts"][1]["days"]) == len(days)

    async def test_feasts_are_costed_at_the_restock_they_came_from(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        # Thirty feasts bought for six gold eleven days ago - well before a
        # 24h window and the week of history its averages read - and four of
        # them eaten inside it. They cost what that restock paid for them,
        # which is only known by replaying the shelf from its first count.
        now = time.time()
        raffle_store.record_feast_counts({1078: 0}, now - 12 * DAY_SECONDS)
        raffle_store.record_feast_counts({1078: 30}, now - 11 * DAY_SECONDS)
        raffle_store.record_feast_counts({1078: 26}, now - 1000)
        restock = raffle_store.get_feast_stock_series(0)[1078].samples[1]
        assert raffle_store.set_feast_addition_cost(restock.log_id, 60_000)

        response = await client.get(
            "/api/food",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        days = (await response.json())["feasts"][0]["days"]
        assert sum(day["used"] for day in days) == 4
        # Two silver each, spent as they were eaten rather than on the day
        # the restock was bought.
        assert sum(day["cost"] for day in days) == 4 * 2_000
        assert days[-1]["cost_avg"] == pytest.approx(4 * 2_000 / 7)

    async def test_a_price_recorded_later_reaches_the_feasts_already_used(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        # A restock nobody has priced is free until an officer prices it, and
        # then everything eaten from it is re-costed on the next read.
        now = time.time()
        raffle_store.record_feast_counts({1078: 10}, now - 3000)
        raffle_store.record_feast_counts({1078: 40}, now - 2000)
        raffle_store.record_feast_counts({1078: 5}, now - 1000)
        headers = self._officer_headers(guild)

        before = await client.get(
            "/api/food", params={"range": "24h"}, headers=headers
        )
        unpriced = (await before.json())["feasts"][0]
        assert sum(day["cost"] for day in unpriced["days"]) == 0
        addition = unpriced["additions"][0]
        assert raffle_store.set_feast_addition_cost(addition["log_id"], 60_000)

        after = await client.get(
            "/api/food", params={"range": "24h"}, headers=headers
        )

        days = (await after.json())["feasts"][0]["days"]
        # Thirty-five used: the ten that were already there cost nothing, and
        # twenty-five of the thirty bought for six gold cost two silver each.
        assert sum(day["used"] for day in days) == 35
        assert sum(day["cost"] for day in days) == 25 * 2_000

    async def test_history_before_the_window_averages_into_its_first_day(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        # Usage from before a 24h window is never drawn, but a seven-day
        # average over that window's days is only that if the week behind it
        # was read too.
        now = time.time()
        raffle_store.record_feast_counts({1078: 200}, now - 5 * DAY_SECONDS)
        raffle_store.record_feast_counts({1078: 130}, now - 4 * DAY_SECONDS)
        raffle_store.record_feast_counts({1078: 123}, now - 600)

        response = await client.get(
            "/api/food",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        tracked = (await response.json())["feasts"][0]
        # The chart and the tables see only the window's own drop of seven.
        assert [point["count"] for point in tracked["points"]] == [123]
        assert [removal["amount"] for removal in tracked["removals"]] == [7]
        # The average behind the newest day carries the seventy from four
        # days before it, which no other part of the payload mentions.
        assert tracked["days"][-1]["used_avg"] == pytest.approx(77 / 7)

    async def test_defaults_to_the_24h_range(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.get(
            "/api/food",
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        assert (await response.json())["range"] == "24h"

    async def test_a_custom_window_is_drawn_between_its_own_edges(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        raffle_store.record_feast_counts({1078: 50}, now - 5000)
        raffle_store.record_feast_counts({1078: 44}, now - 3000)
        # After the window's end, so it belongs to no part of the chart.
        raffle_store.record_feast_counts({1078: 40}, now - 1000)

        response = await client.get(
            "/api/food",
            params={
                "range": "custom",
                "start": str(int(now - 4000)),
                "end": str(int(now - 2000)),
            },
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "custom"
        assert (payload["since"], payload["now"]) == (
            float(int(now - 4000)),
            float(int(now - 2000)),
        )
        tracked = payload["feasts"][0]
        assert [point["count"] for point in tracked["points"]] == [44]
        # The drop into the window is still measured against the count that
        # entered it, which was recorded before the left-hand edge.
        assert [
            (removal["amount"], removal["remaining"])
            for removal in tracked["removals"]
        ] == [(6, 44)]

    async def test_a_custom_window_stops_at_the_present(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        now = time.time()

        response = await client.get(
            "/api/food",
            params={
                "range": "custom",
                "start": str(int(now - 3600)),
                "end": str(int(now + 90 * 86400)),
            },
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        # Nothing has been recorded for a day that has not happened, so the
        # window closes at the moment of the request instead.
        assert payload["now"] <= time.time()

    @pytest.mark.parametrize(
        "params",
        [
            pytest.param({"range": "custom"}, id="no-bounds"),
            pytest.param(
                {"range": "custom", "start": "100"}, id="one-bound"
            ),
            pytest.param(
                {"range": "custom", "start": "abc", "end": "200"},
                id="unreadable",
            ),
            pytest.param(
                {"range": "custom", "start": "200.5", "end": "400"},
                id="fractional",
            ),
            pytest.param(
                {"range": "custom", "start": "400", "end": "200"},
                id="backwards",
            ),
            pytest.param(
                {"range": "custom", "start": "200", "end": "200"},
                id="empty",
            ),
            pytest.param(
                {"range": "custom", "start": "1" * 310, "end": "200"},
                id="too-large-to-hold",
            ),
        ],
    )
    async def test_rejects_a_custom_window_it_cannot_draw(
        self,
        client: TestClient,
        guild: FakeGuild,
        params: dict[str, str],
    ) -> None:
        response = await client.get(
            "/api/food",
            params=params,
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}


    async def test_a_custom_window_never_logs_the_query_it_came_from(
        self,
        client: TestClient,
        guild: FakeGuild,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The custom range is the one query these dashboards read values out
        # of, and both the refusal and the acceptance log a line about it. A
        # marker is planted in every part of the query a caller controls, and
        # none of it may come back out of the console.
        marker = "s3cret-marker-never-log-me"
        now = int(time.time())

        with caplog.at_level("DEBUG"):
            refused = await client.get(
                "/api/food",
                params={
                    "range": "custom",
                    "start": marker,
                    "end": marker,
                    "token": marker,
                },
                headers=self._officer_headers(guild),
            )
            served = await client.get(
                "/api/food",
                params={
                    "range": "custom",
                    "start": str(now - 3600),
                    "end": str(now),
                    "token": marker,
                },
                headers=self._officer_headers(guild),
            )

        assert refused.status == 400
        assert served.status == 200
        # The refusal names a fixed reason and the acceptance a count of days;
        # neither carries any part of the query that produced it, and the
        # session cookie's signing secret never reaches a log either.
        assert marker not in caplog.text
        assert SESSION_SECRET not in caplog.text
        assert "reason=custom-bounds" in caplog.text
        assert "feast usage window; days=0" in caplog.text

    async def test_rejects_a_custom_window_wider_than_a_year(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        now = int(time.time())

        response = await client.get(
            "/api/food",
            params={
                "range": "custom",
                "start": str(now - 400 * 86400),
                "end": str(now),
            },
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}

    async def test_unreachable_discord_returns_503_json(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members.clear()
        guild.fetch_member = AsyncMock(side_effect=forbidden_error(50001))

        response = await client.get(
            "/api/food",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 503
        assert await response.json() == {"error": "unavailable"}


class TestRosterPageGate:
    async def test_unauthenticated_page_shows_sign_in(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get("/admin/roster")

        assert response.status == 401
        assert "Sign in with Discord" in await response.text()

    async def test_member_without_role_gets_officers_only(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/admin/roster",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert "guild roster history" in await response.text()

    async def test_officer_reaches_roster_page(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)

        response = await client.get(
            "/admin/roster",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        assert "Guild Roster" in await response.text()

    async def test_unreachable_discord_returns_503(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members.clear()
        guild.fetch_member = AsyncMock(side_effect=forbidden_error(50001))

        response = await client.get(
            "/admin/roster",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 503


class TestRosterApi:
    def _officer_headers(self, guild: FakeGuild) -> dict[str, str]:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)
        return {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

    async def test_member_without_role_is_forbidden(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/api/roster",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert await response.json() == {"error": "forbidden"}

    async def test_rejects_unknown_range(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.get(
            "/api/roster",
            params={"range": "90d"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}

    async def test_returns_the_line_and_the_changes(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        raffle_store.import_membership_events(
            [
                ImportedMembershipEvent(1, now - 3000, JOIN, "One.1234"),
                ImportedMembershipEvent(2, now - 2000, LEAVE, "Two.5678"),
                ImportedMembershipEvent(
                    3,
                    now - 1000,
                    KICK,
                    "Three.9012",
                    "Officer.3456",
                ),
            ]
        )
        raffle_store.record_member_count(400, 2, now - 500)

        response = await client.get(
            "/api/roster",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "24h"
        assert payload["member_count"] == 400
        assert (payload["joins"], payload["leaves"], payload["kicks"]) == (
            1,
            1,
            1,
        )
        # Newest first, each carrying the count it left the guild at.
        assert [
            (change["kind"], change["name"], change["count"])
            for change in payload["events"]
        ] == [
            (KICK, "Three.9012", 400),
            (LEAVE, "Two.5678", 401),
            (JOIN, "One.1234", 402),
        ]
        assert payload["events"][0]["actor"] == "Officer.3456"
        # The line spans the whole window: an opening vertex, one per change,
        # and a closing one at the moment of the request that carries the
        # count forward to the right-hand edge.
        assert [point["count"] for point in payload["points"]] == [
            401,
            402,
            401,
            400,
            400,
        ]

    async def test_reports_no_line_before_a_count_is_observed(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        raffle_store.import_membership_events(
            [ImportedMembershipEvent(1, time.time() - 100, JOIN, "One.1234")]
        )

        response = await client.get(
            "/api/roster",
            headers=self._officer_headers(guild),
        )

        payload = await response.json()
        assert payload["points"] == []
        assert payload["member_count"] is None
        assert payload["events"][0]["count"] is None

    async def test_defaults_to_the_24h_range(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.get(
            "/api/roster",
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        assert (await response.json())["range"] == "24h"

    async def test_a_custom_window_is_counted_back_from_the_anchor(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        raffle_store.import_membership_events(
            [
                ImportedMembershipEvent(1, now - 5000, JOIN, "One.1234"),
                # Both after the window's end, so the count it closes at has
                # to be recovered by unwinding them from the anchor.
                ImportedMembershipEvent(2, now - 1500, LEAVE, "Two.5678"),
                ImportedMembershipEvent(3, now - 1200, LEAVE, "Three.9012"),
            ]
        )
        raffle_store.record_member_count(400, 2, now - 500)

        response = await client.get(
            "/api/roster",
            params={
                "range": "custom",
                "start": str(int(now - 6000)),
                "end": str(int(now - 2000)),
            },
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "custom"
        assert (payload["since"], payload["now"]) == (
            float(int(now - 6000)),
            float(int(now - 2000)),
        )
        # Only the join falls in the window, and it stands two members above
        # where the roster ended up.
        assert [
            (change["kind"], change["name"], change["count"])
            for change in payload["events"]
        ] == [(JOIN, "One.1234", 402)]
        assert (payload["joins"], payload["leaves"], payload["kicks"]) == (
            1,
            0,
            0,
        )
        assert payload["member_count"] == 402
        assert [point["count"] for point in payload["points"]] == [
            401,
            402,
            402,
        ]

    @pytest.mark.parametrize(
        "params",
        [
            pytest.param({"range": "custom"}, id="no-bounds"),
            pytest.param(
                {"range": "custom", "start": "abc", "end": "200"},
                id="unreadable",
            ),
            pytest.param(
                {"range": "custom", "start": "400", "end": "200"},
                id="backwards",
            ),
            pytest.param(
                {"range": "custom", "start": "200", "end": "9" * 310},
                id="too-large-to-hold",
            ),
        ],
    )
    async def test_rejects_a_custom_window_it_cannot_draw(
        self,
        client: TestClient,
        guild: FakeGuild,
        params: dict[str, str],
    ) -> None:
        response = await client.get(
            "/api/roster",
            params=params,
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}


    async def test_a_custom_window_never_logs_the_query_it_came_from(
        self,
        client: TestClient,
        guild: FakeGuild,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The custom range is the one query these dashboards read values out
        # of, and both the refusal and the acceptance log a line about it. A
        # marker is planted in every part of the query a caller controls, and
        # none of it may come back out of the console.
        marker = "s3cret-marker-never-log-me"
        now = int(time.time())

        with caplog.at_level("DEBUG"):
            refused = await client.get(
                "/api/roster",
                params={
                    "range": "custom",
                    "start": marker,
                    "end": marker,
                    "token": marker,
                },
                headers=self._officer_headers(guild),
            )
            served = await client.get(
                "/api/roster",
                params={
                    "range": "custom",
                    "start": str(now - 3600),
                    "end": str(now),
                    "token": marker,
                },
                headers=self._officer_headers(guild),
            )

        assert refused.status == 400
        assert served.status == 200
        # The refusal names a fixed reason and the acceptance a count of days;
        # neither carries any part of the query that produced it, and the
        # session cookie's signing secret never reaches a log either.
        assert marker not in caplog.text
        assert SESSION_SECRET not in caplog.text
        assert "reason=custom-bounds" in caplog.text
        assert "roster history window; days=0" in caplog.text

    async def test_rejects_a_custom_window_wider_than_a_year(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        now = int(time.time())

        response = await client.get(
            "/api/roster",
            params={
                "range": "custom",
                "start": str(now - 400 * 86400),
                "end": str(now),
            },
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}

    async def test_unreachable_discord_returns_503_json(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members.clear()
        guild.fetch_member = AsyncMock(side_effect=forbidden_error(50001))

        response = await client.get(
            "/api/roster",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 503
        assert await response.json() == {"error": "unavailable"}


class TestPendingInviteApi:
    def _officer_headers(self, guild: FakeGuild) -> dict[str, str]:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)
        return {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

    @staticmethod
    def _row(
        name: str,
        discord_name: str | None = None,
        invited_at: float | None = None,
    ) -> dict[str, object]:
        """One served row, with the columns a test is not about defaulted.

        The tests below are about caching and refusals rather than about the
        payload's shape, which the two tests that assert it in full carry.
        """
        return {
            "name": name,
            "discord_name": discord_name,
            "invited_at": invited_at,
        }

    async def test_member_without_role_is_forbidden(
        self,
        client: TestClient,
        bot: FakeBot,
    ) -> None:
        response = await client.get(
            "/api/pending",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert await response.json() == {"error": "forbidden"}
        bot.build_pending_invite_entries.assert_not_awaited()

    async def test_returns_each_invite_with_its_matched_discord_name(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        headers = self._officer_headers(guild)
        guild.members[77] = member("Applicant")
        bot.build_pending_invite_entries = AsyncMock(
            return_value=PendingInvites(
                [
                    TrialMemberReportEntry("Zebra.9999"),
                    TrialMemberReportEntry("Apple.1234", discord_user_id=77),
                ],
                True,
            )
        )

        response = await client.get("/api/pending", headers=headers)

        assert response.status == 200
        # Alphabetical, and an unmatched account carries no Discord name
        # rather than an empty one.
        assert await response.json() == {
            "available": True,
            "matched": True,
            "invites": [
                {
                    "name": "Apple.1234",
                    "discord_name": "Applicant",
                    "invited_at": None,
                },
                {
                    "name": "Zebra.9999",
                    "discord_name": None,
                    "invited_at": None,
                },
            ],
        }

    async def test_serves_each_invites_moment_rather_than_its_age(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        # The page works the age out from the reader's own clock, so a row
        # served from the five-minute cache reads as truly then as when it was
        # built. An account the GW2 API dated with nothing carries null rather
        # than a stand-in date no invitation was ever sent on.
        headers = self._officer_headers(guild)
        invited = datetime(2026, 6, 17, 21, 30, tzinfo=UTC)
        bot.build_pending_invite_entries = AsyncMock(
            return_value=PendingInvites(
                [
                    TrialMemberReportEntry("Apple.1234"),
                    TrialMemberReportEntry("Zebra.9999"),
                ],
                True,
                {"Apple.1234": invited},
            )
        )

        response = await client.get("/api/pending", headers=headers)

        assert (await response.json())["invites"] == [
            {
                "name": "Apple.1234",
                "discord_name": None,
                "invited_at": invited.timestamp(),
            },
            {
                "name": "Zebra.9999",
                "discord_name": None,
                "invited_at": None,
            },
        ]

    async def test_is_built_once_and_served_from_the_cache(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        headers = self._officer_headers(guild)
        bot.build_pending_invite_entries = AsyncMock(
            return_value=PendingInvites(
                [TrialMemberReportEntry("Apple.1234")], True
            )
        )

        first = await client.get("/api/pending", headers=headers)
        second = await client.get("/api/pending", headers=headers)

        assert first.status == 200
        assert await first.json() == await second.json()
        # Building the list costs a GW2 API call and a forum index refresh, so
        # a second page load inside the TTL must not pay for it again.
        bot.build_pending_invite_entries.assert_awaited_once()

    async def test_an_unresolved_name_is_not_cached_as_unknown(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        # A name Discord could not answer for is deliberately not cached by
        # the name lookup, so caching the payload built from it would pin the
        # applicant to "Unknown" for the rest of the TTL anyway.
        headers = self._officer_headers(guild)
        bot.build_pending_invite_entries = AsyncMock(
            return_value=PendingInvites(
                [TrialMemberReportEntry("Apple.1234", discord_user_id=77)],
                True,
            )
        )

        unknown = await client.get("/api/pending", headers=headers)
        guild.members[77] = member("Applicant")
        recovered = await client.get("/api/pending", headers=headers)

        assert (await unknown.json())["invites"] == [
            self._row("Apple.1234", "Unknown")
        ]
        assert (await recovered.json())["invites"] == [
            self._row("Apple.1234", "Applicant")
        ]

    async def test_a_member_actually_called_unknown_is_still_cached(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        # Failure is carried by the resolved names themselves, not inferred
        # from the rendered name, so a member whose display name really is
        # "Unknown" does not cost a rebuild on every page load.
        headers = self._officer_headers(guild)
        guild.members[77] = member("Unknown")
        bot.build_pending_invite_entries = AsyncMock(
            return_value=PendingInvites(
                [TrialMemberReportEntry("Apple.1234", discord_user_id=77)],
                True,
            )
        )

        first = await client.get("/api/pending", headers=headers)
        second = await client.get("/api/pending", headers=headers)

        assert (await first.json())["invites"] == [
            self._row("Apple.1234", "Unknown")
        ]
        assert await second.json() == await first.json()
        bot.build_pending_invite_entries.assert_awaited_once()

    async def test_reports_the_section_off_without_the_gw2_settings(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        headers = self._officer_headers(guild)
        bot.gw2_api_enabled = False
        bot._config = make_config_without_gw2()

        response = await client.get("/api/pending", headers=headers)

        assert response.status == 200
        # The settings are named, so the page can tell the reader which
        # /settings subcommands turn the section on.
        assert await response.json() == {
            "available": False,
            "invites": [],
            "missing": ["gw2_api_key", "gw2_guild_id"],
        }
        bot.build_pending_invite_entries.assert_not_awaited()

    async def test_a_settings_change_drops_the_cached_list(
        self,
        client: TestClient,
        web_server: WebServer,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        # The server outlives a change to the guild the list was read from, so
        # the bot drops the cache rather than letting the old guild's invites
        # be served for the rest of the TTL.
        headers = self._officer_headers(guild)
        bot.build_pending_invite_entries = AsyncMock(
            side_effect=[
                PendingInvites([TrialMemberReportEntry("Old.1234")], True),
                PendingInvites([TrialMemberReportEntry("New.5678")], True),
            ]
        )

        first = await client.get("/api/pending", headers=headers)
        web_server.clear_pending_invites()
        second = await client.get("/api/pending", headers=headers)

        assert (await first.json())["invites"] == [
            self._row("Old.1234")
        ]
        assert (await second.json())["invites"] == [
            self._row("New.5678")
        ]

    async def test_unreachable_gw2_api_returns_503_json(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        headers = self._officer_headers(guild)
        bot.build_pending_invite_entries = AsyncMock(
            side_effect=aiohttp.ClientError("boom")
        )

        response = await client.get("/api/pending", headers=headers)

        assert response.status == 503
        assert await response.json() == {"error": "unavailable"}

    async def test_a_failed_build_is_not_cached(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        headers = self._officer_headers(guild)
        bot.build_pending_invite_entries = AsyncMock(
            side_effect=[
                aiohttp.ClientError("boom"),
                PendingInvites([TrialMemberReportEntry("Apple.1234")], True),
            ]
        )

        failed = await client.get("/api/pending", headers=headers)
        recovered = await client.get("/api/pending", headers=headers)

        assert failed.status == 503
        assert await recovered.json() == {
            "available": True,
            "matched": True,
            "invites": [self._row("Apple.1234")],
        }

    async def test_a_database_failure_is_reported_rather_than_raised(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        # The Trial forum index the match reads lives in SQLite, and a locked
        # database would otherwise reach the reader as an uncontrolled 500.
        headers = self._officer_headers(guild)
        bot.build_pending_invite_entries = AsyncMock(
            side_effect=SQLAlchemyError("database is locked")
        )

        response = await client.get("/api/pending", headers=headers)

        assert response.status == 503
        assert await response.json() == {"error": "unavailable"}

    async def test_an_unread_forum_is_neither_claimed_nor_cached(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
    ) -> None:
        # Every entry comes back unmatched when Discord refuses the forum,
        # which is not evidence that nobody applied - so the page is told, and
        # the answer is not kept for the next five minutes.
        headers = self._officer_headers(guild)
        bot.build_pending_invite_entries = AsyncMock(
            side_effect=[
                PendingInvites([TrialMemberReportEntry("Apple.1234")], False),
                PendingInvites(
                    [TrialMemberReportEntry("Apple.1234", discord_user_id=77)],
                    True,
                ),
            ]
        )
        guild.members[77] = member("Applicant")

        unmatched = await client.get("/api/pending", headers=headers)
        rebuilt = await client.get("/api/pending", headers=headers)

        assert await unmatched.json() == {
            "available": True,
            "matched": False,
            "invites": [self._row("Apple.1234")],
        }
        assert await rebuilt.json() == {
            "available": True,
            "matched": True,
            "invites": [self._row("Apple.1234", "Applicant")],
        }

    async def test_failure_logging_omits_the_upstream_detail(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        headers = self._officer_headers(guild)
        bot.build_pending_invite_entries = AsyncMock(
            side_effect=aiohttp.ClientError("key=secret-value")
        )

        with caplog.at_level(logging.DEBUG):
            await client.get("/api/pending", headers=headers)

        assert "secret-value" not in caplog.text
        assert "error_type=ClientError" in caplog.text


class TestGoldPageGate:
    async def test_unauthenticated_page_shows_sign_in(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get("/admin/gold")

        assert response.status == 401
        assert "Sign in with Discord" in await response.text()

    async def test_member_without_role_gets_officers_only(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/admin/gold",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert "guild bank gold history" in await response.text()

    async def test_officer_reaches_gold_page(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)

        response = await client.get(
            "/admin/gold",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        assert "Guild Bank" in await response.text()

    async def test_unreachable_discord_returns_503(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members.clear()
        guild.fetch_member = AsyncMock(side_effect=forbidden_error(50001))

        response = await client.get(
            "/admin/gold",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 503


class TestGoldApi:
    def _officer_headers(self, guild: FakeGuild) -> dict[str, str]:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)
        return {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

    def _record(
        self,
        raffle_store: RaffleStore,
        now: float,
        entries: list[tuple[int, float, str, str, int]],
    ) -> None:
        raffle_store.import_gold_movements(
            [
                GoldLedgerEntry(
                    event_id=event_id,
                    username=username,
                    operation=operation,
                    coins=coins,
                    event_time=datetime.fromtimestamp(
                        now + offset, UTC
                    ).isoformat(),
                )
                for event_id, offset, operation, username, coins in entries
            ]
        )

    async def test_member_without_role_is_forbidden(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/api/gold",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert await response.json() == {"error": "forbidden"}

    async def test_rejects_unknown_range(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.get(
            "/api/gold",
            params={"range": "90d"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}

    async def test_returns_the_line_and_the_movements(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        self._record(
            raffle_store,
            now,
            [
                (1, -3000, DEPOSIT, "One.1234", 500_000),
                (2, -2000, WITHDRAW, "Two.5678", 200_000),
                (3, -1000, DEPOSIT, "Three.9012", 100_000),
            ],
        )
        raffle_store.record_stash_balance(900_000, now - 500)

        response = await client.get(
            "/api/gold",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "24h"
        assert payload["coins"] == 900_000
        assert (payload["deposited"], payload["withdrawn"], payload["net"]) == (
            600_000,
            200_000,
            400_000,
        )
        # Newest first, each carrying the balance it left the bank at.
        assert [
            (item["operation"], item["name"], item["coins"], item["after"])
            for item in payload["movements"]
        ] == [
            (DEPOSIT, "Three.9012", 100_000, 900_000),
            (WITHDRAW, "Two.5678", 200_000, 800_000),
            (DEPOSIT, "One.1234", 500_000, 1_000_000),
        ]
        # The line spans the whole window: an opening vertex, one per
        # movement, and a closing one at the moment of the request that
        # carries the balance forward to the right-hand edge.
        assert [point["coins"] for point in payload["points"]] == [
            500_000,
            1_000_000,
            800_000,
            900_000,
            900_000,
        ]

    async def test_reports_no_line_before_a_balance_is_observed(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        self._record(
            raffle_store, now, [(1, -100, DEPOSIT, "One.1234", 500_000)]
        )

        response = await client.get(
            "/api/gold",
            headers=self._officer_headers(guild),
        )

        payload = await response.json()
        assert payload["points"] == []
        assert payload["coins"] is None
        assert payload["movements"][0]["after"] is None

    async def test_defaults_to_the_24h_range(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.get(
            "/api/gold",
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        assert (await response.json())["range"] == "24h"

    async def test_a_custom_window_is_measured_back_from_the_anchor(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        self._record(
            raffle_store,
            now,
            [
                (1, -5000, DEPOSIT, "One.1234", 500_000),
                # Both after the window's end, so the balance it closes at has
                # to be recovered by unwinding them from the anchor.
                (2, -1500, WITHDRAW, "Two.5678", 200_000),
                (3, -1200, WITHDRAW, "Three.9012", 100_000),
            ],
        )
        raffle_store.record_stash_balance(900_000, now - 500)

        response = await client.get(
            "/api/gold",
            params={
                "range": "custom",
                "start": str(int(now - 6000)),
                "end": str(int(now - 2000)),
            },
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "custom"
        # Only the deposit falls in the window, and it stands 300,000 above
        # where the bank ended up.
        assert [
            (item["operation"], item["name"], item["after"])
            for item in payload["movements"]
        ] == [(DEPOSIT, "One.1234", 1_200_000)]
        assert payload["coins"] == 1_200_000

    async def test_serving_names_no_account_or_balance(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The guild's holdings and who moved them are the page's whole
        # subject; the console has no business carrying either.
        now = time.time()
        self._record(
            raffle_store, now, [(1, -100, WITHDRAW, "Secret.1234", 4_242_424)]
        )
        raffle_store.record_stash_balance(4_242_424, now - 50)

        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            response = await client.get(
                "/api/gold",
                headers=self._officer_headers(guild),
            )

        assert response.status == 200
        assert "Secret.1234" not in caplog.text
        assert "4242424" not in caplog.text
        assert "Served gold history; range=24h movements=1" in caplog.text

    async def test_rejects_a_custom_window_wider_than_a_year(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        now = int(time.time())

        response = await client.get(
            "/api/gold",
            params={
                "range": "custom",
                "start": str(now - 400 * 86400),
                "end": str(now),
            },
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}

    async def test_unreachable_discord_returns_503_json(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members.clear()
        guild.fetch_member = AsyncMock(side_effect=forbidden_error(50001))

        response = await client.get(
            "/api/gold",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 503
        assert await response.json() == {"error": "unavailable"}


class TestEventStatsPageGate:
    async def test_unauthenticated_page_shows_sign_in(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get("/admin/events")

        assert response.status == 401
        assert "Sign in with Discord" in await response.text()

    async def test_member_without_role_gets_officers_only(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/admin/events",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert "guild event statistics" in await response.text()

    async def test_officer_reaches_the_events_page(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)

        response = await client.get(
            "/admin/events",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 200
        assert "Event Statistics" in await response.text()

    async def test_the_page_follows_its_own_role(
        self,
        bot: FakeBot,
        guild: FakeGuild,
    ) -> None:
        # /settings roles events_page sets the page apart from the raffle
        # officers the other admin pages start from.
        guild.members[SESSION_USER_ID] = SimpleNamespace(
            display_name="Kitty", roles=[SimpleNamespace(id=777)]
        )
        server = WebServer(
            cast(Gw2Bot, bot),
            replace(make_config(), events_page_role_id=777),
            cast(aiohttp.ClientSession, None),
        )
        test_client = TestClient(await quiet_test_server(server.app))
        try:
            headers = {
                "Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"
            }
            events = await test_client.get("/admin/events", headers=headers)
            gold = await test_client.get("/admin/gold", headers=headers)
        finally:
            await test_client.close()

        assert events.status == 200
        assert gold.status == 403

    async def test_unreachable_discord_returns_503(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        guild.members.clear()
        guild.fetch_member = AsyncMock(side_effect=forbidden_error(50001))

        response = await client.get(
            "/admin/events",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 503


class TestEventStatsApi:
    def _officer_headers(self, guild: FakeGuild) -> dict[str, str]:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)
        return {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

    def _run(
        self,
        store: EventStore,
        ended_ago: timedelta,
        *,
        title: str = "Kitty Cleanup",
        leader: int = 42,
        requirements: str = "Bring food.",
        mentee_enabled: bool = False,
        seated: tuple[int, ...] = (),
        mentee: int | None = None,
    ) -> None:
        """Run one event to its end, the way the maintenance pass would."""
        start = datetime.now(UTC) - ended_ago - timedelta(minutes=90)
        event = store.create_event(
            category=EventCategory.FRACTAL,
            title=title,
            description="d",
            channel_id=1234,
            leader_discord_id=leader,
            start_time=start,
            duration_minutes=90,
            repeat_frequency=RepeatFrequency.NONE,
            repeat_days=(),
            requirements=requirements,
            mentee_enabled=mentee_enabled,
        )
        occurrence = store.create_occurrence(event.event_id, start)
        for user_id in seated:
            store.add_signup(
                occurrence_id=occurrence.occurrence_id,
                discord_user_id=user_id,
                role=None,
                assigned_role=None,
                flex_roles=(),
                waitlisted=False,
            )
        if mentee is not None:
            store.set_signup_mentee(
                occurrence.occurrence_id, mentee, True, start
            )
        store.set_occurrence_status(
            occurrence.occurrence_id, EventStatus.OVER
        )

    async def test_member_without_role_is_forbidden(
        self,
        client: TestClient,
    ) -> None:
        response = await client.get(
            "/api/admin/events",
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert await response.json() == {"error": "forbidden"}

    async def test_rejects_unknown_range(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.get(
            "/api/admin/events",
            params={"range": "90d"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid range"}

    async def test_an_empty_window_reads_as_nothing_run(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.get(
            "/api/admin/events",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "24h"
        assert (
            payload["runs"],
            payload["minutes"],
            payload["participants"],
            payload["top_commanders"],
            payload["top_commander_runs"],
        ) == (0, 0, 0, [], 0)
        assert payload["commanders"] == []
        assert payload["commanders_complete"] is True
        assert payload["points"] == []
        assert payload["mentees"] == []
        assert payload["without_mentee"] == []
        assert payload["without_requirements"] == []

    async def test_returns_the_windows_figures_and_tables(
        self,
        client: TestClient,
        guild: FakeGuild,
        store: EventStore,
    ) -> None:
        guild.members[42] = member("Commander Kitty")
        guild.members[43] = member("Commander Pup")
        guild.members[7] = member("Mentee Kitty")
        # Before the window: counted in the mentee's whole history only.
        self._run(
            store,
            timedelta(days=3),
            mentee_enabled=True,
            seated=(7,),
            mentee=7,
        )
        self._run(
            store,
            timedelta(hours=5),
            title="Raid Night",
            requirements="",
            mentee_enabled=True,
            seated=(7, 8),
            mentee=7,
        )
        # Offers the mentee slot nobody took.
        self._run(
            store,
            timedelta(hours=3),
            title="Open World",
            leader=43,
            requirements="None",
            mentee_enabled=True,
            seated=(8, 9),
        )
        self._run(store, timedelta(hours=1), title="Raid Night")

        response = await client.get(
            "/api/admin/events",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["runs"] == 3
        assert payload["minutes"] == 270
        # 7, 8, 9 on the rosters, and both commanders.
        assert payload["participants"] == 5
        assert payload["top_commanders"] == ["Commander Kitty"]
        assert payload["top_commander_runs"] == 2
        assert [
            (point["count"], point["title"], point["commander"])
            for point in payload["points"]
        ] == [
            (1, "Raid Night", "Commander Kitty"),
            (2, "Open World", "Commander Pup"),
            (3, "Raid Night", "Commander Kitty"),
        ]
        assert payload["mentees"] == [
            {
                "name": "Mentee Kitty",
                "asked": 1,
                "completed": 1,
                "completed_all_time": 2,
            }
        ]
        # Each of the three runs is its own event here, and only the last
        # one did not offer the mentee slot.
        assert payload["without_mentee"] == [
            {
                "title": "Raid Night",
                "category": "Fractal",
                "commander": "Commander Kitty",
                "runs": 1,
                "last": payload["without_mentee"][0]["last"],
            }
        ]
        assert [
            row["title"] for row in payload["without_requirements"]
        ] == ["Open World", "Raid Night"]

    async def test_tied_commanders_are_all_named(
        self,
        client: TestClient,
        guild: FakeGuild,
        store: EventStore,
    ) -> None:
        guild.members[42] = member("Zed")
        guild.members[43] = member("Amy")
        self._run(store, timedelta(hours=2), leader=42)
        self._run(store, timedelta(hours=1), leader=43)

        response = await client.get(
            "/api/admin/events",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        payload = await response.json()
        assert payload["top_commanders"] == ["Amy", "Zed"]
        assert payload["top_commander_runs"] == 1

    async def test_every_commander_is_listed_with_their_runs(
        self,
        bot: FakeBot,
        client: TestClient,
        guild: FakeGuild,
        store: EventStore,
    ) -> None:
        bot.http.get_members.return_value = [
            member_entry(42, "kitty", commander=True, nick="Commander Kitty"),
            member_entry(
                44, "idle", commander=True, global_name="Idle Commander"
            ),
            member_entry(45, "bystander", global_name="Not A Commander"),
            member_entry(46, "plain_username", commander=True),
        ]
        # 43 led a run in the window and has lost the role since.
        guild.members[43] = member("Former Commander")
        self._run(store, timedelta(hours=3), leader=42)
        self._run(store, timedelta(hours=2), leader=43)
        self._run(store, timedelta(hours=1), leader=42)

        response = await client.get(
            "/api/admin/events",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        # Most runs first, then by name.
        assert payload["commanders"] == [
            {"commander": "Commander Kitty", "runs": 2},
            {"commander": "Former Commander", "runs": 1},
            {"commander": "Idle Commander", "runs": 0},
            {"commander": "plain_username", "runs": 0},
        ]
        assert payload["commanders_complete"] is True
        bot.http.get_members.assert_awaited_once_with(
            GUILD_ID, server_module.MEMBER_LIST_PAGE_SIZE, None
        )
        # The list carried the role holders' names, so none was looked up.
        guild.fetch_member.assert_not_awaited()
        bot.fetch_user.assert_not_awaited()

    async def test_the_member_list_is_read_a_page_at_a_time(
        self,
        bot: FakeBot,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        size = server_module.MEMBER_LIST_PAGE_SIZE
        first = [
            member_entry(1000 + index, f"member{index}")
            for index in range(size - 1)
        ]
        first.append(member_entry(5000, "first", commander=True))
        bot.http.get_members.side_effect = [
            first,
            [member_entry(6000, "second", commander=True)],
        ]

        response = await client.get(
            "/api/admin/events",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        payload = await response.json()
        assert payload["commanders"] == [
            {"commander": "first", "runs": 0},
            {"commander": "second", "runs": 0},
        ]
        assert [
            call.args for call in bot.http.get_members.await_args_list
        ] == [(GUILD_ID, size, None), (GUILD_ID, size, 5000)]

    async def test_an_everyone_role_makes_every_member_a_commander(
        self,
        bot: FakeBot,
        guild: FakeGuild,
    ) -> None:
        # @everyone's id is the server's own, and Discord leaves it out of
        # each member's roles in the list.
        bot.http.get_members.return_value = [
            member_entry(42, "kitty"),
            member_entry(43, "pup"),
        ]
        server = WebServer(
            cast(Gw2Bot, bot),
            replace(make_config(), event_create_role_id=GUILD_ID),
            cast(aiohttp.ClientSession, None),
        )
        test_client = TestClient(await quiet_test_server(server.app))
        try:
            response = await test_client.get(
                "/api/admin/events",
                params={"range": "24h"},
                headers=self._officer_headers(guild),
            )
            payload = await response.json()
        finally:
            await test_client.close()

        assert payload["commanders"] == [
            {"commander": "kitty", "runs": 0},
            {"commander": "pup", "runs": 0},
        ]
        assert payload["commanders_complete"] is True

    async def test_a_refused_member_list_lists_only_who_led_a_run(
        self,
        bot: FakeBot,
        client: TestClient,
        guild: FakeGuild,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Discord refuses the member list while the Server Members Intent is
        # off for the application.
        bot.http.get_members.side_effect = forbidden_error(50001)
        guild.members[42] = member("Commander Kitty")
        self._run(store, timedelta(hours=1), leader=42)

        with caplog.at_level(logging.WARNING, logger="gw2bot"):
            response = await client.get(
                "/api/admin/events",
                params={"range": "24h"},
                headers=self._officer_headers(guild),
            )

        assert response.status == 200
        payload = await response.json()
        assert payload["runs"] == 1
        assert payload["commanders"] == [
            {"commander": "Commander Kitty", "runs": 1}
        ]
        assert payload["commanders_complete"] is False
        assert "Server Members Intent" in caplog.text

    async def test_an_unreachable_member_list_keeps_the_rest_of_the_page(
        self,
        bot: FakeBot,
        client: TestClient,
        guild: FakeGuild,
        store: EventStore,
    ) -> None:
        bot.http.get_members.side_effect = aiohttp.ClientConnectionError()
        self._run(store, timedelta(hours=1), leader=42)

        response = await client.get(
            "/api/admin/events",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["runs"] == 1
        assert payload["commanders_complete"] is False

    async def test_the_member_list_is_cached_between_loads(
        self,
        bot: FakeBot,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        bot.http.get_members.return_value = [
            member_entry(42, "kitty", commander=True)
        ]
        headers = self._officer_headers(guild)

        for range_key in ("24h", "7d"):
            response = await client.get(
                "/api/admin/events",
                params={"range": range_key},
                headers=headers,
            )
            assert response.status == 200

        assert bot.http.get_members.await_count == 1

    async def test_a_refusal_is_not_asked_again_on_every_load(
        self,
        bot: FakeBot,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        bot.http.get_members.side_effect = forbidden_error(50001)
        headers = self._officer_headers(guild)

        for _ in range(2):
            response = await client.get(
                "/api/admin/events",
                params={"range": "24h"},
                headers=headers,
            )
            assert (await response.json())["commanders_complete"] is False

        assert bot.http.get_members.await_count == 1

    async def test_a_failed_read_rides_the_last_list(
        self,
        bot: FakeBot,
        client: TestClient,
        guild: FakeGuild,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            server_module, "COMMANDER_ROSTER_CACHE_TTL_SECONDS", -1
        )
        bot.http.get_members.side_effect = [
            [member_entry(42, "kitty", commander=True)],
            unknown_guild_error(),
        ]
        headers = self._officer_headers(guild)

        payloads = []
        for _ in range(2):
            response = await client.get(
                "/api/admin/events",
                params={"range": "24h"},
                headers=headers,
            )
            payloads.append(await response.json())

        assert bot.http.get_members.await_count == 2
        assert payloads[1]["commanders"] == [{"commander": "kitty", "runs": 0}]
        assert payloads[1]["commanders_complete"] is True

    async def test_an_unreadable_history_leaves_only_all_time_unknown(
        self,
        client: TestClient,
        guild: FakeGuild,
        store: EventStore,
    ) -> None:
        self._run(store, timedelta(hours=1), seated=(7,), mentee=7)

        with patch.object(
            store,
            "get_mentee_completions",
            side_effect=SQLAlchemyError("locked"),
        ):
            response = await client.get(
                "/api/admin/events",
                params={"range": "24h"},
                headers=self._officer_headers(guild),
            )

        assert response.status == 200
        payload = await response.json()
        assert payload["runs"] == 1
        assert payload["mentees"][0]["completed"] == 1
        assert payload["mentees"][0]["completed_all_time"] is None

    async def test_an_unresolvable_name_reads_as_unknown(
        self,
        client: TestClient,
        guild: FakeGuild,
        store: EventStore,
    ) -> None:
        self._run(store, timedelta(hours=1), leader=4242)

        response = await client.get(
            "/api/admin/events",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        payload = await response.json()
        assert payload["top_commanders"] == ["Unknown"]

    async def test_titles_and_names_never_reach_the_log(
        self,
        bot: FakeBot,
        client: TestClient,
        guild: FakeGuild,
        store: EventStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        guild.members[42] = member("Secret Commander Name")
        bot.http.get_members.return_value = [
            member_entry(
                44,
                "secret_username",
                commander=True,
                nick="Secret Idle Commander",
            )
        ]
        with caplog.at_level(logging.DEBUG, logger="gw2bot"):
            self._run(
                store,
                timedelta(hours=1),
                title="Secret Event Title",
                requirements="Secret requirements text",
                seated=(7,),
                mentee=7,
            )
            response = await client.get(
                "/api/admin/events",
                params={"range": "24h"},
                headers=self._officer_headers(guild),
            )

        assert response.status == 200
        assert "Recorded a finished event run" in caplog.text
        assert "Listed event commanders" in caplog.text
        assert "Served event statistics" in caplog.text
        assert "Secret Event Title" not in caplog.text
        assert "Secret requirements text" not in caplog.text
        assert "Secret Commander Name" not in caplog.text
        assert "Secret Idle Commander" not in caplog.text
        assert "secret_username" not in caplog.text

    async def test_the_response_carries_no_discord_ids(
        self,
        bot: FakeBot,
        client: TestClient,
        guild: FakeGuild,
        store: EventStore,
    ) -> None:
        # The page names people; it has no use for their account ids.
        bot.http.get_members.return_value = [
            member_entry(555666777, "idle", commander=True)
        ]
        self._run(
            store,
            timedelta(hours=1),
            leader=987654321,
            mentee_enabled=True,
            seated=(123456789,),
            mentee=123456789,
        )

        response = await client.get(
            "/api/admin/events",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        body = await response.text()
        assert "987654321" not in body
        assert "123456789" not in body
        assert "555666777" not in body


class TestRememberedDashboardWindows:
    """The window a member picks on a dashboard is the one it reopens on.

    Every history dashboard reads the same way, so each case runs against all
    three rather than being written out once for the feast page and trusted
    for the other two.
    """

    def _officer_headers(self, guild: FakeGuild) -> dict[str, str]:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)
        return {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

    @pytest.mark.parametrize(
        ("path", "dashboard"),
        [("/api/food", "food"), ("/api/roster", "roster"),
         ("/api/gold", "gold"), ("/api/admin/events", "events")],
    )
    async def test_a_picked_preset_is_stored_and_reopened(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
        path: str,
        dashboard: str,
    ) -> None:
        headers = self._officer_headers(guild)

        picked = await client.get(path, params={"range": "7d"}, headers=headers)

        assert picked.status == 200
        assert (await picked.json())["range"] == "7d"
        assert raffle_store.get_dashboard_range(
            SESSION_USER_ID, dashboard
        ) == StoredRange("7d")

        # A page opening without a window asks for the stored one, and is told
        # that is what it got.
        reopened = await client.get(path, headers=headers)

        assert reopened.status == 200
        payload = await reopened.json()
        assert payload["range"] == "7d"
        assert payload["remembered"] is True
        assert payload["now"] - payload["since"] == pytest.approx(
            7 * 24 * 60 * 60, abs=5
        )

    @pytest.mark.parametrize(
        "path",
        ["/api/food", "/api/roster", "/api/gold", "/api/admin/events"],
    )
    async def test_a_picked_pair_of_dates_is_reopened_as_it_was_served(
        self,
        client: TestClient,
        guild: FakeGuild,
        path: str,
    ) -> None:
        headers = self._officer_headers(guild)
        now = time.time()
        since = int(now - 5 * 86400)
        until = int(now - 86400)

        picked = await client.get(
            path,
            params={
                "range": "custom",
                "start": str(since),
                "end": str(until),
            },
            headers=headers,
        )

        assert picked.status == 200

        reopened = await client.get(path, headers=headers)

        assert reopened.status == 200
        payload = await reopened.json()
        assert payload["range"] == "custom"
        assert payload["remembered"] is True
        # The same two edges, so the page fills its date fields with the pair
        # the member picked rather than with a window of the same width.
        assert (payload["since"], payload["now"]) == (
            float(since),
            float(until),
        )

    @pytest.mark.parametrize(
        ("path", "dashboard"),
        [("/api/food", "food"), ("/api/roster", "roster"),
         ("/api/gold", "gold"), ("/api/admin/events", "events")],
    )
    async def test_a_pair_ending_today_is_remembered_by_the_day_it_names(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
        path: str,
        dashboard: str,
    ) -> None:
        now = time.time()
        since = int(now - 2 * 86400)
        # The last second of today, which is what the picker sends for a
        # window ending on today's date.
        end_of_today = int(now + 3600)

        response = await client.get(
            path,
            params={
                "range": "custom",
                "start": str(since),
                "end": str(end_of_today),
            },
            headers=self._officer_headers(guild),
        )

        assert response.status == 200
        payload = await response.json()
        # Only as much of today as has happened is drawn...
        assert payload["now"] <= time.time()
        # ...but the day the member asked for is what is remembered, so the
        # rest of it is there on their next visit instead of the window
        # stopping at the moment they pressed Apply.
        assert raffle_store.get_dashboard_range(
            SESSION_USER_ID, dashboard
        ) == StoredRange("custom", since, end_of_today)

    @pytest.mark.parametrize(
        "path",
        ["/api/food", "/api/roster", "/api/gold", "/api/admin/events"],
    )
    async def test_a_first_visit_gets_the_default_and_says_so(
        self,
        client: TestClient,
        guild: FakeGuild,
        path: str,
    ) -> None:
        response = await client.get(
            path, headers=self._officer_headers(guild)
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "24h"
        # Nothing was picked, so nothing is claimed to have been remembered.
        assert payload["remembered"] is False

    @pytest.mark.parametrize(
        ("path", "dashboard"),
        [("/api/food", "food"), ("/api/roster", "roster"),
         ("/api/gold", "gold"), ("/api/admin/events", "events")],
    )
    async def test_windows_are_kept_per_member_and_per_dashboard(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
        path: str,
        dashboard: str,
    ) -> None:
        other_user_id = 202
        guild.members[other_user_id] = member("Other Kitty", officer=True)
        await client.get(
            path,
            params={"range": "30d"},
            headers=self._officer_headers(guild),
        )

        # Another member on the same dashboard, and this member on another
        # one, are both untouched by that choice.
        assert raffle_store.get_dashboard_range(other_user_id, dashboard) is (
            None
        )
        for other in ("food", "roster", "gold", "events"):
            if other == dashboard:
                continue
            assert raffle_store.get_dashboard_range(
                SESSION_USER_ID, other
            ) is None

    @pytest.mark.parametrize(
        ("dashboard", "path", "stored"),
        [
            ("food", "/api/food", StoredRange("90d")),
            ("roster", "/api/roster", StoredRange("")),
            ("gold", "/api/gold", StoredRange("custom", 400, 200)),
            ("events", "/api/admin/events", StoredRange("1y")),
        ],
    )
    async def test_a_stored_window_it_cannot_draw_falls_back_to_the_default(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
        dashboard: str,
        path: str,
        stored: StoredRange,
    ) -> None:
        # A row written by another release, or edited by hand: a preset this
        # page does not offer, a window named nothing at all, and a pair that
        # runs backwards.
        raffle_store.set_dashboard_range(SESSION_USER_ID, dashboard, stored)

        response = await client.get(
            path, headers=self._officer_headers(guild)
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "24h"
        assert payload["remembered"] is False

    async def test_a_stored_pair_that_has_been_overtaken_stops_at_the_present(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        raffle_store.set_dashboard_range(
            SESSION_USER_ID,
            "food",
            StoredRange("custom", int(now - 86400), int(now + 30 * 86400)),
        )

        response = await client.get(
            "/api/food", headers=self._officer_headers(guild)
        )

        assert response.status == 200
        payload = await response.json()
        assert payload["range"] == "custom"
        # Nothing has been recorded for a moment that has not happened.
        assert payload["now"] <= time.time()

    async def test_a_refused_window_is_not_remembered(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        headers = self._officer_headers(guild)
        await client.get("/api/food", params={"range": "7d"}, headers=headers)

        refused = await client.get(
            "/api/food", params={"range": "90d"}, headers=headers
        )

        assert refused.status == 400
        # The window that was drawn is still the one that is kept.
        assert raffle_store.get_dashboard_range(
            SESSION_USER_ID, "food"
        ) == StoredRange("7d")

    async def test_a_database_failure_still_serves_the_page(
        self,
        client: TestClient,
        guild: FakeGuild,
        bot: FakeBot,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        store = cast(RaffleStore, bot.raffle_store)
        headers = self._officer_headers(guild)
        with caplog.at_level(logging.WARNING):
            with patch.object(
                store,
                "set_dashboard_range",
                side_effect=SQLAlchemyError("no"),
            ):
                picked = await client.get(
                    "/api/food", params={"range": "7d"}, headers=headers
                )
            with patch.object(
                store,
                "get_dashboard_range",
                side_effect=SQLAlchemyError("no"),
            ):
                reopened = await client.get("/api/food", headers=headers)

        assert picked.status == 200
        assert (await picked.json())["range"] == "7d"
        assert reopened.status == 200
        assert (await reopened.json())["range"] == "24h"
        assert "Could not remember a food window" in caplog.text
        assert "Could not read a remembered feast usage window" in caplog.text


def _log_time(moment: float) -> str:
    """A guild-log timestamp for ``moment``, in the API's own spelling."""
    return datetime.fromtimestamp(moment, UTC).isoformat().replace(
        "+00:00", "Z"
    )


class TestFoodAdditions:
    """The Additions table: each observed restock, its depositor and cost."""

    def _officer_headers(self, guild: FakeGuild) -> dict[str, str]:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)
        return {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

    def _restocked(
        self,
        raffle_store: RaffleStore,
        now: float,
        *,
        deposit_at: float | None = None,
        username: str = "Cook.1234",
    ) -> None:
        raffle_store.record_feast_counts({1078: 10}, now - 3000)
        raffle_store.record_feast_counts({1078: 40}, now - 1000)
        if deposit_at is None:
            return
        raffle_store.initialize_cursor(100)
        raffle_store.process_events(
            [
                feast_deposit(
                    101,
                    username=username,
                    count=30,
                    event_time=_log_time(deposit_at),
                )
            ]
        )

    async def test_returns_each_restock_with_its_depositor(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        self._restocked(raffle_store, now, deposit_at=now - 2000)

        response = await client.get(
            "/api/food",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        payload = await response.json()
        additions = payload["feasts"][0]["additions"]
        assert [
            (addition["amount"], addition["remaining"], addition["users"])
            for addition in additions
        ] == [(30, 40, ["Cook.1234"])]
        # Nobody has priced it yet, which is what the page marks.
        assert additions[0]["cost"] is None
        assert additions[0]["log_id"] > 0
        # A feast with no records still carries the key.
        assert payload["feasts"][1]["additions"] == []

    async def test_a_restock_the_log_cannot_explain_names_nobody(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        self._restocked(raffle_store, now)

        response = await client.get(
            "/api/food",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        additions = (await response.json())["feasts"][0]["additions"]
        assert [addition["users"] for addition in additions] == [[]]

    async def test_a_deposit_after_the_reading_belongs_to_a_later_one(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        # The poll reads the new count after the deposit that raised it, so a
        # deposit logged later cannot be the one this reading saw.
        now = time.time()
        self._restocked(raffle_store, now, deposit_at=now - 500)

        response = await client.get(
            "/api/food",
            params={"range": "24h"},
            headers=self._officer_headers(guild),
        )

        additions = (await response.json())["feasts"][0]["additions"]
        assert [addition["users"] for addition in additions] == [[]]

    async def test_a_recorded_cost_is_served_with_its_restock(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        now = time.time()
        self._restocked(raffle_store, now, deposit_at=now - 2000)
        headers = self._officer_headers(guild)
        listed = await (
            await client.get(
                "/api/food", params={"range": "24h"}, headers=headers
            )
        ).json()
        log_id = listed["feasts"][0]["additions"][0]["log_id"]

        stored = await client.post(
            "/api/food/cost",
            json={"log_id": log_id, "cost": 123_456},
            headers=headers,
        )

        assert stored.status == 200
        assert await stored.json() == {"log_id": log_id, "cost": 123_456}
        reloaded = await (
            await client.get(
                "/api/food", params={"range": "24h"}, headers=headers
            )
        ).json()
        assert reloaded["feasts"][0]["additions"][0]["cost"] == 123_456

    async def test_a_cost_of_nothing_is_an_answer(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        # Every box left blank means the restock cost nothing, which is a
        # recorded price rather than a missing one.
        now = time.time()
        self._restocked(raffle_store, now, deposit_at=now - 2000)
        headers = self._officer_headers(guild)
        listed = await (
            await client.get(
                "/api/food", params={"range": "24h"}, headers=headers
            )
        ).json()
        log_id = listed["feasts"][0]["additions"][0]["log_id"]

        await client.post(
            "/api/food/cost",
            json={"log_id": log_id, "cost": 0},
            headers=headers,
        )

        reloaded = await (
            await client.get(
                "/api/food", params={"range": "24h"}, headers=headers
            )
        ).json()
        assert reloaded["feasts"][0]["additions"][0]["cost"] == 0


class TestFoodCostApi:
    def _officer_headers(self, guild: FakeGuild) -> dict[str, str]:
        guild.members[SESSION_USER_ID] = member("Kitty", officer=True)
        return {"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"}

    def _priceable(self, raffle_store: RaffleStore) -> int:
        now = time.time()
        raffle_store.record_feast_counts({1078: 10}, now - 3000)
        raffle_store.record_feast_counts({1078: 40}, now - 1000)
        series = raffle_store.get_feast_stock_series(0.0)
        return series[1078].samples[-1].log_id

    async def test_member_without_role_is_forbidden(
        self,
        client: TestClient,
    ) -> None:
        response = await client.post(
            "/api/food/cost",
            json={"log_id": 1, "cost": 100},
            headers={"Cookie": f"{auth.SESSION_COOKIE}={session_cookie()}"},
        )

        assert response.status == 403
        assert await response.json() == {"error": "forbidden"}

    async def test_rejects_a_malformed_body(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.post(
            "/api/food/cost",
            data="not json",
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid request"}

    @pytest.mark.parametrize(
        "body",
        [
            {"cost": 100},
            {"log_id": 1},
            {"log_id": "1", "cost": 100},
            {"log_id": 1, "cost": "100"},
            {"log_id": 1, "cost": -1},
            {"log_id": 0, "cost": 100},
            {"log_id": True, "cost": 100},
            {"log_id": 1, "cost": True},
            {"log_id": 1, "cost": MAX_FEAST_COST_COPPER + 1},
        ],
    )
    async def test_rejects_a_cost_it_cannot_read(
        self,
        client: TestClient,
        guild: FakeGuild,
        body: dict[str, object],
    ) -> None:
        response = await client.post(
            "/api/food/cost",
            json=body,
            headers=self._officer_headers(guild),
        )

        assert response.status == 400
        assert await response.json() == {"error": "invalid request"}

    async def test_refuses_a_restock_that_is_not_there(
        self,
        client: TestClient,
        guild: FakeGuild,
    ) -> None:
        response = await client.post(
            "/api/food/cost",
            json={"log_id": 4242, "cost": 100},
            headers=self._officer_headers(guild),
        )

        assert response.status == 404
        assert await response.json() == {"error": "unknown restock"}

    async def test_refuses_a_row_that_is_not_a_restock(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
    ) -> None:
        # A removal's row is a real row of a tracked feast, so only the rule
        # that a price belongs to a rise keeps it from being priced through
        # a hand-made request.
        now = time.time()
        raffle_store.record_feast_counts({1078: 10}, now - 3000)
        raffle_store.record_feast_counts({1078: 40}, now - 2000)
        raffle_store.record_feast_counts({1078: 30}, now - 1000)
        samples = raffle_store.get_feast_stock_series(0.0)[1078].samples
        headers = self._officer_headers(guild)

        for sample in (samples[0], samples[-1]):
            response = await client.post(
                "/api/food/cost",
                json={"log_id": sample.log_id, "cost": 100},
                headers=headers,
            )

            assert response.status == 404
            assert await response.json() == {"error": "unknown restock"}

        assert raffle_store.get_feast_addition_costs(
            [sample.log_id for sample in samples]
        ) == {}

    async def test_a_failed_write_is_reported_without_its_cause(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        log_id = self._priceable(raffle_store)
        with patch.object(
            raffle_store,
            "set_feast_addition_cost",
            side_effect=SQLAlchemyError("secret-connection-string"),
        ):
            with caplog.at_level(logging.DEBUG, logger="gw2bot"):
                response = await client.post(
                    "/api/food/cost",
                    json={"log_id": log_id, "cost": 100},
                    headers=self._officer_headers(guild),
                )

        assert response.status == 500
        assert await response.json() == {"error": "cost unavailable"}
        assert "secret-connection-string" not in caplog.text

    async def test_a_ledger_that_cannot_be_read_still_draws_the_page(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The chart and the removals are what the page is read for, so an
        # unreadable deposit ledger costs the Additions table its names and
        # nothing else.
        self._priceable(raffle_store)
        with patch.object(
            raffle_store,
            "get_feast_restocks",
            side_effect=SQLAlchemyError("secret-connection-string"),
        ):
            with caplog.at_level(logging.DEBUG, logger="gw2bot"):
                response = await client.get(
                    "/api/food",
                    params={"range": "24h"},
                    headers=self._officer_headers(guild),
                )

        assert response.status == 200
        payload = await response.json()
        assert [
            addition["users"]
            for addition in payload["feasts"][0]["additions"]
        ] == [[]]
        assert "secret-connection-string" not in caplog.text

    async def test_costs_that_cannot_be_read_leave_the_column_empty(
        self,
        client: TestClient,
        guild: FakeGuild,
        raffle_store: RaffleStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        log_id = self._priceable(raffle_store)
        raffle_store.set_feast_addition_cost(log_id, 5000, SESSION_USER_ID)
        with patch.object(
            raffle_store,
            "get_feast_addition_costs",
            side_effect=SQLAlchemyError("secret-connection-string"),
        ):
            with caplog.at_level(logging.DEBUG, logger="gw2bot"):
                response = await client.get(
                    "/api/food",
                    params={"range": "24h"},
                    headers=self._officer_headers(guild),
                )

        assert response.status == 200
        payload = await response.json()
        assert [
            addition["cost"]
            for addition in payload["feasts"][0]["additions"]
        ] == [None]
        assert "secret-connection-string" not in caplog.text
