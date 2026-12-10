"""会话与 token 的越权访问测试(横向权限,IDOR)。

背景:会话的**列表**接口一直按 user 过滤,但详情/消息/聊天/转人工这些
按 ID 访问的入口此前是裸查 —— 任何登录用户可以枚举 conversation_id
读写别人的会话。修复后这些入口统一走归属校验(不属于自己的返回 404,
不向探测者确认"该 ID 存在但属于别人")。

同文件还覆盖 refresh token 冒充 access 的防护:
access 与 refresh 同密钥同算法签发,若 decode_access_token 不校验
type claim,7 天寿命的 refresh 可以直接当 access 用,且登出吊销
(只针对 refresh 的 jti)对它不生效。
"""

import uuid

from httpx import AsyncClient

from tests.integration.helpers import create_conversation

PWD = "test123456"


async def _register_and_login(client: AsyncClient, username: str) -> dict[str, str]:
    """注册并登录,返回 Bearer 请求头。"""
    r = await client.post(
        "/api/v1/auth/register", json={"username": username, "password": PWD}
    )
    assert r.status_code == 200, r.text
    r = await client.post(
        "/api/v1/auth/login", json={"username": username, "password": PWD}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['data']['access_token']}"}


async def _other_user_headers(client: AsyncClient) -> dict[str, str]:
    return await _register_and_login(client, f"u{uuid.uuid4().hex[:12]}")


# ── 会话 IDOR ───────────────────────────────────────────


async def test_不能读别人的会话详情(client: AsyncClient, auth_headers: dict):
    conv_id = await create_conversation(client, auth_headers)
    other = await _other_user_headers(client)

    r = await client.get(f"/api/v1/conversations/{conv_id}", headers=other)
    assert r.status_code == 404, "别人的会话应该按不存在处理,不能泄露存在性"


async def test_不能读别人的会话消息(client: AsyncClient, auth_headers: dict):
    conv_id = await create_conversation(client, auth_headers)
    other = await _other_user_headers(client)

    r = await client.get(f"/api/v1/conversations/{conv_id}/messages", headers=other)
    assert r.status_code == 404


async def test_不能往别人的会话里发消息(client: AsyncClient, auth_headers: dict):
    """聊天接口是最危险的入口:别人能在你的会话里留下用户消息。"""
    conv_id = await create_conversation(client, auth_headers)
    other = await _other_user_headers(client)

    r = await client.post(
        "/api/v1/chat",
        json={"conversation_id": conv_id, "message": "冒充者发言"},
        headers=other,
    )
    assert r.status_code == 404

    # 原用户的会话里也不该出现这条消息
    msgs = (
        await client.get(
            f"/api/v1/conversations/{conv_id}/messages", headers=auth_headers
        )
    ).json()["data"]["items"]
    assert not any("冒充者" in m["content"] for m in msgs)


async def test_不能替别人触发转人工(client: AsyncClient, auth_headers: dict):
    conv_id = await create_conversation(client, auth_headers)
    other = await _other_user_headers(client)

    r = await client.post(
        f"/api/v1/conversations/{conv_id}/handoff", json={"reason": "x"}, headers=other
    )
    assert r.status_code == 404

    conv = (
        await client.get(f"/api/v1/conversations/{conv_id}", headers=auth_headers)
    ).json()["data"]
    assert conv["status"] == 1, "别人的转人工请求不该改变会话状态"


async def test_不能读别人的转人工信号(client: AsyncClient, auth_headers: dict):
    conv_id = await create_conversation(client, auth_headers)
    other = await _other_user_headers(client)

    r = await client.get(
        f"/api/v1/conversations/{conv_id}/handoff-signal", headers=other
    )
    assert r.status_code == 404


# ── refresh token 不能冒充 access token ──────────────────


async def test_refresh_token不能当access_token用(
    client: AsyncClient, auth_headers: dict
):
    """登出吊销 refresh 后,拿它冒充 access 仍必须被拒。

    这是修复的核心断言:登出只吊销 refresh 的 jti(黑名单),access
    校验不查黑名单。若 decode_access_token 不看 type claim,
    吊销对"拿 refresh 冒充 access"完全不生效。
    """
    username = f"u{uuid.uuid4().hex[:12]}"
    await client.post(
        "/api/v1/auth/register", json={"username": username, "password": PWD}
    )
    tokens = (
        await client.post(
            "/api/v1/auth/login", json={"username": username, "password": PWD}
        )
    ).json()["data"]

    # 未登出时,refresh 也不能当 access 用(type 不对)
    r = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
    )
    assert r.status_code == 401, "refresh token 不应能通过 access 校验"

    # 登出吊销后同样不行(不能绕过吊销)
    await client.post(
        "/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]}
    )
    r = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
    )
    assert r.status_code == 401
