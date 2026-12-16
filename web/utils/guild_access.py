"""
대시보드 길드 접근 권한 헬퍼.

Discord `/users/@me/guilds` 응답의 `owner`/`permissions` 값으로
사용자가 실제로 관리(MANAGE_GUILD 또는 ADMINISTRATOR)할 수 있는 길드만 허용한다.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Iterable, List, Optional

import httpx
from fastapi import HTTPException, Request

from web.utils.discord_oauth import DiscordOAuthClient, OAuthToken

log = logging.getLogger(__name__)

ADMINISTRATOR = 0x8
MANAGE_GUILD = 0x20
# 세션에 저장된 길드 권한을 Discord에서 다시 확인하는 주기(초)
GUILD_RECHECK_SECONDS = 300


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
    checked_at = session.get("guilds_checked_at") or 0
    if not force and time.time() - checked_at < GUILD_RECHECK_SECONDS:
        guilds = filter_manageable(session.get("guilds") or [], target_guild_id)
        session["guilds"] = guilds
        return guilds

    token_data = session.get("token")
    if not token_data or not token_data.get("access_token"):
        session.clear()
        raise HTTPException(status_code=403, detail="다시 로그인해 주세요.")
    try:
        guilds = await fetch_manageable_guilds(oauth_client, token_data, target_guild_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            session.clear()
            raise HTTPException(status_code=403, detail="다시 로그인해 주세요.")
        log.warning("Failed to refresh guild permissions: %s", exc)
        raise HTTPException(status_code=503, detail="Discord 권한 확인에 실패했습니다. 잠시 후 다시 시도해 주세요.")
    except Exception as exc:  # 시간 초과 포함: 오래된 권한으로 계속 진행하지 않는다.
        log.warning("Failed to refresh guild permissions: %r", exc)
        raise HTTPException(status_code=503, detail="Discord 권한 확인에 실패했습니다. 잠시 후 다시 시도해 주세요.")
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
