"""JWT 工具:签发与解析 access / refresh token。

使用 PyJWT(活跃维护),不使用 python-jose(已停滞)。
载荷采用标准 claim: sub(username)、iat、exp。
- access token:type="access"(短寿,stateless,不查黑名单)
- refresh token:type="refresh" + jti(UUID4),可吊销(走 Redis 黑名单)
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from jwt import ExpiredSignatureError, InvalidTokenError

from app.common.exceptions.handler import AppException
from app.config.settings import get_settings


def create_access_token(
    subject: int,
    username: str,
    expires_minutes: int | None = None,
) -> str:
    """签发 JWT access token。

    Args:
        subject: 用户 ID(作为 sub claim)
        username: 用户名(方便日志/调试)
        expires_minutes: 过期分钟数;None 时读 settings.ACCESS_TOKEN_EXPIRE_MINUTES

    Returns:
        编码后的 JWT 字符串(eyJhbGci...)
    """
    settings = get_settings()
    minutes = (
        expires_minutes
        if expires_minutes is not None
        else settings.ACCESS_TOKEN_EXPIRE_MINUTES
    )
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": str(subject),  # JWT 规范要求 sub 是字符串
        "username": username,
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=minutes),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any]:
    """解析 JWT access token,返回载荷。

    Args:
        token: JWT 字符串

    Returns:
        载荷字典(含 sub/username/type/iat/exp)

    Raises:
        AppException(401, "token 已过期"): token 过期
        AppException(401, "token 无效"): 签名错/格式错/未通过校验
        AppException(401, "token 类型错误"): type != "access" 的 token 冒充 access

    注意:必须校验 type claim。refresh token 与 access 同密钥同算法签发,
    若不区分类型,7 天寿命的 refresh 可以直接当 access 用,而且登出吊销
    (只针对 refresh 的 jti)对它完全不生效 —— access 校验不查黑名单。
    """
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
        )
    except ExpiredSignatureError:
        raise AppException(401, "token 已过期")
    except InvalidTokenError:
        raise AppException(401, "token 无效")
    if payload.get("type") != "access":
        raise AppException(401, "token 类型错误")
    return payload


def create_refresh_token(
    subject: int,
    username: str,
    expires_days: int | None = None,
) -> tuple[str, str]:
    """签发 refresh token,返回 (token, jti)。

    refresh token 用于续签 access token,可吊销(走 Redis 黑名单)。
    载荷含 jti(UUID4 hex)作为黑名单索引,type="refresh" 区分 access。

    Args:
        subject: 用户 ID
        username: 用户名
        expires_days: 过期天数;None 时读 settings.REFRESH_TOKEN_EXPIRE_DAYS

    Returns:
        (token, jti) 元组;jti 用于黑名单索引
    """
    settings = get_settings()
    days = (
        expires_days if expires_days is not None else settings.REFRESH_TOKEN_EXPIRE_DAYS
    )
    now = datetime.now(UTC)
    jti = uuid.uuid4().hex
    payload: dict[str, Any] = {
        "sub": str(subject),
        "username": username,
        "type": "refresh",
        "jti": jti,
        "iat": now,
        "exp": now + timedelta(days=days),
    }
    return jwt.encode(
        payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM
    ), jti


def decode_refresh_token(token: str) -> dict[str, Any]:
    """解析 refresh token,返回载荷。

    Args:
        token: refresh token 字符串

    Returns:
        载荷字典(含 sub/username/type/jti/iat/exp)

    Raises:
        AppException(401, "refresh token 已过期"): 过期
        AppException(401, "refresh token 无效"): 签名错/格式错
    """
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
        )
        return payload
    except ExpiredSignatureError:
        raise AppException(401, "refresh token 已过期")
    except InvalidTokenError:
        raise AppException(401, "refresh token 无效")
