from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from bot.services.config_service import GuildConfigStore
from bot.services.log_service import SpamLogService
from config import AppConfig, DashboardConfig, DiscordAppConfig, OAuthConfig, SpamDefaults
from web.main import create_app, validate_session_secret
from web.routes import dashboard
from web.utils.discord_oauth import OAuthToken
from web.utils.event_hub import event_hub

SECRET = "test-session-secret-0123456789abcdef"
MY_GUILD = 111  # 사용자가 MANAGE_GUILD 권한을 가진 길드
MEMBER_GUILD = 222  # 사용자가 일반 멤버인 길드
OTHER_GUILD = 333  # 사용자가 속하지 않은 길드


class FakeOAuthClient:
    def __init__(self, guilds):
        self.guilds = guilds
        self.bot_token = None

    def authorization_url(self, state: str) -> str:
        return f"https://discord.test/authorize?state={state}"

    async def exchange_code(self, code: str) -> OAuthToken:
        return OAuthToken(access_token="at", refresh_token=None, token_type="Bearer", expires_in=0)

    async def fetch_user(self, token):
        return {"id": "42", "username": "tester"}

    async def fetch_guilds(self, token):
        return list(self.guilds)

    async def fetch_guild(self, guild_id, bot_token):
        return None

    async def fetch_guild_member(self, guild_id, user_id, bot_token):
        return None

    async def fetch_guild_channels(self, guild_id, bot_token):
        return []


def _app_config(secret: str = SECRET) -> AppConfig:
    return AppConfig(
        discord=DiscordAppConfig(token=""),
        oauth=OAuthConfig(client_id="cid", client_secret="cs", redirect_uri="http://localhost/cb"),
        dashboard=DashboardConfig(session_secret=secret),
        database_url="sqlite://",
        spam_defaults=SpamDefaults(),
    )


USER_GUILDS = [
    {"id": str(MY_GUILD), "name": "mine", "owner": False, "permissions": str(0x20)},
    {"id": str(MEMBER_GUILD), "name": "member", "owner": False, "permissions": "0"},
]


@pytest.fixture
def services(session_factory):
    store = GuildConfigStore(session_factory, SpamDefaults())
    logs = SpamLogService(session_factory)
    for gid in (MY_GUILD, MEMBER_GUILD, OTHER_GUILD):
        store.get_or_create(gid)
    return store, logs


@pytest.fixture
def client(services):
    store, logs = services
    app = create_app(_app_config(), store, logs)
    app.state.oauth_client = FakeOAuthClient(USER_GUILDS)
    with TestClient(app) as c:
        resp = c.get("/auth/login", follow_redirects=False)
        state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
        resp = c.get(f"/auth/callback?code=x&state={state}", follow_redirects=False)
        assert resp.status_code == 302
        yield c


def _points(logs: SpamLogService, guild_id: int) -> int:
    return sum(row["points"] for row in logs.fetch_user_points(guild_id) if row["user_id"] == 7)


# --- P0: 길드 관리 권한 강제 ---

@pytest.mark.parametrize("guild_id", [MEMBER_GUILD, OTHER_GUILD])
def test_cannot_adjust_points_in_unmanaged_guild(client, services, guild_id):
    _, logs = services
    before = _points(logs, guild_id)
    resp = client.post(
        f"/guilds/{guild_id}/users/adjust",
        data={"user_id": 7, "delta": 100},
        follow_redirects=False,
    )
    assert resp.status_code == 403
    assert _points(logs, guild_id) == before


def test_manual_add_does_not_grant_access(client):
    resp = client.post("/guilds/add", data={"guild_id": OTHER_GUILD}, follow_redirects=False)
    assert resp.status_code == 403
    resp = client.get(f"/guilds/{OTHER_GUILD}?tab=users")
    assert resp.status_code == 403


@pytest.mark.parametrize("path", [
    f"/guilds/{OTHER_GUILD}?tab=logs",
    f"/guilds/{MEMBER_GUILD}?tab=users",
])
def test_cannot_view_unmanaged_guild(client, path):
    assert client.get(path).status_code == 403


def test_cannot_change_settings_or_delete_unmanaged_guild(client, services):
    store, _ = services
    resp = client.post(
        f"/guilds/{OTHER_GUILD}/settings",
        data={"spam_limit": 1, "time_window": 1, "mention_limit": 1, "new_user_minutes": 1},
        follow_redirects=False,
    )
    assert resp.status_code == 403
    resp = client.post("/guilds/delete", data={"guild_id": OTHER_GUILD}, follow_redirects=False)
    assert resp.status_code == 403
    assert OTHER_GUILD in {cfg.guild_id for cfg in store.list_all()}


def test_manage_list_and_index_only_show_managed_guilds(client):
    page = client.get("/guilds/manage").text
    assert f"/?guild_id={MY_GUILD}" in page
    assert f"/?guild_id={OTHER_GUILD}" not in page
    page = client.get(f"/?guild_id={OTHER_GUILD}").text
    assert f'value="{OTHER_GUILD}"' not in page


def test_managed_guild_still_works(client, services):
    _, logs = services
    before = _points(logs, MY_GUILD)
    resp = client.post(
        f"/guilds/{MY_GUILD}/users/adjust",
        data={"user_id": 7, "delta": 5},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert _points(logs, MY_GUILD) == before + 5
    assert client.get(f"/guilds/{MY_GUILD}?tab=settings").status_code == 200


def test_permission_revocation_is_rechecked(client, monkeypatch):
    from web.utils import guild_access

    client.app.state.oauth_client.guilds = [dict(USER_GUILDS[0], permissions="0")]
    monkeypatch.setattr(guild_access, "GUILD_RECHECK_SECONDS", 0)
    assert client.get(f"/guilds/{MY_GUILD}?tab=settings").status_code == 403


# --- P0: SSE 인증과 길드 분리 ---

def test_sse_requires_login(services):
    store, logs = services
    app = create_app(_app_config(), store, logs)
    app.state.oauth_client = FakeOAuthClient(USER_GUILDS)
    with TestClient(app) as c:
        assert c.get("/events").status_code == 403


def _fake_request(app, session, disconnect_after: int):
    calls = {"n": 0}
    scope = {"type": "http", "method": "GET", "path": "/events", "headers": [], "app": app, "session": session}
    request = Request(scope)

    async def is_disconnected():
        calls["n"] += 1
        return calls["n"] > disconnect_after

    request.is_disconnected = is_disconnected  # type: ignore[method-assign]
    return request


def test_sse_only_streams_managed_guild_events(services):
    store, logs = services
    app = create_app(_app_config(), store, logs)
    oauth = FakeOAuthClient(USER_GUILDS)
    app.state.oauth_client = oauth
    session = {"user": {"id": "42"}, "guilds": USER_GUILDS, "token": {"access_token": "at"}, "guilds_checked_at": 9e18}

    async def run():
        request = _fake_request(app, session, disconnect_after=10)
        response = await dashboard.sse_events(request, oauth, app.state.config, user=session["user"])
        body = response.body_iterator
        first = asyncio.ensure_future(body.__anext__())
        await asyncio.sleep(0)
        for gid in (OTHER_GUILD, MEMBER_GUILD, MY_GUILD):
            await event_hub.publish("new_log", {"guild_id": gid, "user_id": 1, "reason": "r", "details": "secret"})
        chunk = await asyncio.wait_for(first, timeout=5)
        await body.aclose()
        return chunk

    chunk = asyncio.run(run())
    payload = json.loads(chunk[len("data: "):].strip())
    assert payload["data"]["guild_id"] == MY_GUILD


# --- P0: 세션 서명 키 기본값 제거 ---

@pytest.mark.parametrize("secret", ["", "replace-me", "short"])
def test_app_refuses_to_start_without_strong_session_secret(services, secret):
    store, logs = services
    with pytest.raises(RuntimeError):
        create_app(_app_config(secret), store, logs)


def test_config_has_no_hardcoded_session_secret(monkeypatch):
    import config

    monkeypatch.delenv("DASHBOARD_SESSION_SECRET", raising=False)
    monkeypatch.setattr(config, "_ensure_env_loaded", lambda: None)
    cfg = config.load_config()
    with pytest.raises(RuntimeError):
        validate_session_secret(cfg.dashboard.session_secret)


# --- 권한 재확인 실패 시 fail closed ---

import httpx  # noqa: E402

from web.utils import guild_access  # noqa: E402


def _timeout_error():
    return httpx.ReadTimeout("timed out")


def _server_error():
    req = httpx.Request("GET", "https://discord.test/api/users/@me/guilds")
    return httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req))


class FailingOAuthClient(FakeOAuthClient):
    def __init__(self, guilds, error_factory):
        super().__init__(guilds)
        self.error_factory = error_factory
        self.fail = True

    async def fetch_guilds(self, token):
        if self.fail:
            raise self.error_factory()
        return list(self.guilds)


@pytest.mark.parametrize("error_factory", [_timeout_error, _server_error, lambda: RuntimeError("boom")])
def test_recheck_failure_denies_writes_and_reads(client, services, monkeypatch, error_factory):
    _, logs = services
    failing = FailingOAuthClient(USER_GUILDS, error_factory)
    client.app.state.oauth_client = failing
    monkeypatch.setattr(guild_access, "GUILD_RECHECK_SECONDS", 0)

    before = _points(logs, MY_GUILD)
    resp = client.post(
        f"/guilds/{MY_GUILD}/users/adjust",
        data={"user_id": 7, "delta": 100},
        follow_redirects=False,
    )
    assert resp.status_code == 503
    assert _points(logs, MY_GUILD) == before
    assert client.get(f"/guilds/{MY_GUILD}?tab=users").status_code == 503
    assert client.get(f"/guilds/{MY_GUILD}?tab=logs").status_code == 503
    assert client.get("/events").status_code == 503

    # 재확인이 다시 성공하면 정상 동작으로 돌아온다.
    failing.fail = False
    assert client.get(f"/guilds/{MY_GUILD}?tab=settings").status_code == 200


def test_recheck_without_token_is_denied():
    session = {"user": {"id": "42"}, "guilds": USER_GUILDS, "guilds_checked_at": 0}
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "session": session})

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(guild_access.refresh_session_guilds(request, FakeOAuthClient(USER_GUILDS)))
    assert exc_info.value.status_code == 403
    assert "user" not in session


def _sse_setup(services, error_factory, checked_at):
    store, logs = services
    app = create_app(_app_config(), store, logs)
    oauth = FailingOAuthClient(USER_GUILDS, error_factory)
    oauth.fail = False
    app.state.oauth_client = oauth
    session = {
        "user": {"id": "42"},
        "guilds": USER_GUILDS,
        "token": {"access_token": "at"},
        "guilds_checked_at": checked_at,
    }
    return app, oauth, session


async def _open_stream(app, oauth, session):
    request = _fake_request(app, session, disconnect_after=1000)
    response = await dashboard.sse_events(request, oauth, app.state.config, user=session["user"])
    body = response.body_iterator
    first = asyncio.ensure_future(body.__anext__())
    await asyncio.sleep(0.05)
    return body, first


async def _next_data(body, first):
    """다음 data 청크(하트비트 무시). 스트림이 닫히면 None."""
    try:
        chunk = await asyncio.wait_for(first, timeout=3)
        while not chunk.startswith("data: "):
            chunk = await asyncio.wait_for(body.__anext__(), timeout=3)
    except StopAsyncIteration:
        return None
    await body.aclose()
    return chunk


@pytest.mark.parametrize("error_factory", [_timeout_error, _server_error])
def test_sse_opened_just_before_deadline_stops_after_failed_recheck(services, error_factory):
    """확인 후 299.8초에 연결한 스트림은 300초에 재확인해야 하며, 실패하면 로그를 전달하지 않는다."""
    checked_at = time.time() - guild_access.GUILD_RECHECK_SECONDS + 0.2
    app, oauth, session = _sse_setup(services, error_factory, checked_at)

    async def run():
        body, first = await _open_stream(app, oauth, session)
        await asyncio.sleep(0.3)  # 세션의 재확인 기한이 지남
        oauth.fail = True
        # 같은 세션의 HTTP 요청도 재확인 실패로 503
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "session": session})
        with pytest.raises(HTTPException) as exc_info:
            await guild_access.refresh_session_guilds(request, oauth)
        assert exc_info.value.status_code == 503
        await event_hub.publish("new_log", {"guild_id": MY_GUILD, "user_id": 1, "reason": "r", "details": "secret"})
        return await _next_data(body, first)

    assert asyncio.run(run()) is None


@pytest.mark.parametrize("error_factory", [_timeout_error, _server_error])
def test_failed_session_recheck_closes_open_streams_immediately(services, error_factory):
    """스트림 자체의 기한 전이라도 같은 세션의 재확인이 실패하면 즉시 닫힌다."""
    app, oauth, session = _sse_setup(services, error_factory, time.time())

    async def run():
        body, first = await _open_stream(app, oauth, session)
        oauth.fail = True
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "session": session})
        with pytest.raises(HTTPException) as exc_info:
            await guild_access.refresh_session_guilds(request, oauth, force=True)
        assert exc_info.value.status_code == 503
        await event_hub.publish("new_log", {"guild_id": MY_GUILD, "user_id": 1, "reason": "r", "details": "secret"})
        return await _next_data(body, first)

    assert asyncio.run(run()) is None


def test_sse_still_delivers_when_recheck_succeeds(services):
    checked_at = time.time() - guild_access.GUILD_RECHECK_SECONDS + 0.2
    app, oauth, session = _sse_setup(services, _timeout_error, checked_at)

    async def run():
        body, first = await _open_stream(app, oauth, session)
        await asyncio.sleep(0.3)
        await event_hub.publish("new_log", {"guild_id": MY_GUILD, "user_id": 1, "reason": "r", "details": "d"})
        return await _next_data(body, first)

    chunk = asyncio.run(run())
    assert chunk is not None and json.loads(chunk[len("data: "):])["data"]["guild_id"] == MY_GUILD


def test_missing_token_denied_even_with_fresh_cache():
    session = {"user": {"id": "42"}, "guilds": USER_GUILDS, "guilds_checked_at": time.time()}
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "session": session})
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(guild_access.refresh_session_guilds(request, FakeOAuthClient(USER_GUILDS)))
    assert exc_info.value.status_code == 403
