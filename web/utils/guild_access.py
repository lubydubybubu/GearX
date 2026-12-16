"""
대시보드 길드 접근 권한 헬퍼.

Discord `/users/@me/guilds` 응답의 `owner`/`permissions` 값으로
사용자가 실제로 관리(MANAGE_GUILD 또는 ADMINISTRATOR)할 수 있는 길드만 허용한다.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any, Dict, Iterable, List, Optional, Set

import httpx
from fastapi import HTTPException, Request

from web.utils.discord_oauth import DiscordOAuthClient, OAuthToken

log = logging.getLogger(__name__)

ADMINISTRATOR = 0x8
MANAGE_GUILD = 0x20
# 세션에 저장된 길드 권한을 Discord에서 다시 확인하는 주기(초)
GUILD_RECHECK_SECONDS = 300

# 세션별로 열린 SSE 스트림. 세션의 재확인이 실패하면 모두 즉시 닫는다.
_session_streams: Dict[str, Set[asyncio.Event]] = {}


def session_key(session: Dict[str, Any]) -> str:
    """서명된 세션 쿠키 안의 임의 식별자(없으면 만든다)."""
    sid = session.get("sid")
    if not sid:
        sid = secrets.token_urlsafe(16)
        session["sid"] = sid
    return sid


def recheck_deadline(session: Dict[str, Any]) -> float:
    """세션의 마지막 성공 확인 시각 기준 다음 재확인 시각(time.time())."""
    return float(session.get("guilds_checked_at") or 0) + GUILD_RECHECK_SECONDS


def register_stream(sid: str) -> asyncio.Event:
    closed = asyncio.Event()
    _session_streams.setdefault(sid, set()).add(closed)
    return closed


def unregister_stream(sid: str, closed: asyncio.Event) -> None:
    streams = _session_streams.get(sid)
    if streams is not None:
        streams.discard(closed)
        if not streams:
            _session_streams.pop(sid, None)


def close_session_streams(sid: Optional[str]) -> None:
    if not sid:
        return
    for closed in _session_streams.pop(sid, set()):
        closed.set()


def _deny(session: Dict[str, Any], status_code: int, detail: str, *, clear: bool) -> HTTPException:
    close_session_streams(session.get("sid"))
    if clear:
        session.clear()
    return HTTPException(status_code=status_code, detail=detail)


def is_manageable(guild: Dict[str, Any]) -> bool:
    if guild.get("owner"):
        return True
    try:
        perms = int(guild.get("permissions") or 0)
    except (TypeError, ValueError):
        return False
    return bool(perms & (ADMINISTRATOR | MANAGE_GUILD))


def filter_manageable(
    guilds: Iterable[Dict[str, Any]],
    target_guild_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """관리 권한이 있는 길드만 남기고 세션에 필요한 최소 필드만 유지한다."""
    result: List[Dict[str, Any]] = []
    for g in guilds:
        if "id" not in g or not is_manageable(g):
            continue
        if target_guild_id and str(g.get("id")) != str(target_guild_id):
            continue
        result.append({
            "id": str(g["id"]),
            "name": g.get("name"),
            "owner": bool(g.get("owner")),
            "permissions": str(g.get("permissions") or "0"),
        })
    return result


async def fetch_manageable_guilds(
    oauth_client: DiscordOAuthClient,
    token_data: Dict[str, Any],
    target_guild_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    token = OAuthToken(
        access_token=token_data["access_token"],
        refresh_token=None,
        token_type=token_data.get("token_type", "Bearer"),
        expires_in=0,
    )
    guilds = await oauth_client.fetch_guilds(token)
    return filter_manageable(guilds, target_guild_id)


async def refresh_session_guilds(
    request: Request,
    oauth_client: DiscordOAuthClient,
    target_guild_id: Optional[int] = None,
    *,
    force: bool = False,
) -> List[Dict[str, Any]]:
    """
    세션의 관리 가능 길드 목록을 주기적으로 Discord에서 다시 확인한다.
    재확인 시점이 되면 반드시 성공해야 한다(fail closed):
    - 토큰이 없거나 401이면 세션을 비우고 403
    - 시간 초과·네트워크·기타 오류면 이전 권한을 쓰지 않고 503
    """
    session = request.session
    session_key(session)
    token_data = session.get("token")
    if not token_data or not token_data.get("access_token"):
        raise _deny(session, 403, "다시 로그인해 주세요.", clear=True)

    if not force and time.time() < recheck_deadline(session):
        guilds = filter_manageable(session.get("guilds") or [], target_guild_id)
        session["guilds"] = guilds
        return guilds

    try:
        guilds = await fetch_manageable_guilds(oauth_client, token_data, target_guild_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            raise _deny(session, 403, "다시 로그인해 주세요.", clear=True)
        log.warning("Failed to refresh guild permissions: %s", exc)
        raise _deny(session, 503, "Discord 권한 확인에 실패했습니다. 잠시 후 다시 시도해 주세요.", clear=False)
    except Exception as exc:  # 시간 초과 포함: 오래된 권한으로 계속 진행하지 않는다.
        log.warning("Failed to refresh guild permissions: %r", exc)
        raise _deny(session, 503, "Discord 권한 확인에 실패했습니다. 잠시 후 다시 시도해 주세요.", clear=False)
    session["guilds"] = guilds
    session["guilds_checked_at"] = time.time()
    return guilds


def find_guild(guilds: Iterable[Dict[str, Any]], guild_id: int) -> Optional[Dict[str, Any]]:
    for g in guilds:
        try:
            if int(g["id"]) == guild_id:
                return g
        except (KeyError, TypeError, ValueError):
            continue
    return None
