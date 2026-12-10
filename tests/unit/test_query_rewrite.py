"""Query Rewrite 的单元测试:触发条件、输出校验、降级契约。

改写「质量」(模型是否真的把「那发票呢」改成「发票的开具时效」)
依赖真实 LLM,由集成/评测层验证;本文件测的是不依赖 LLM 的行为契约。
"""

from types import SimpleNamespace

import pytest

from app.ai.rag import query_rewrite as qr
from app.ai.rag.query_rewrite import _format_history, _needs_rewrite, rewrite


# 构造 ORM Message 形态的替身(sender_type/content 属性)
def _msg(sender: str, content: str) -> SimpleNamespace:
    return SimpleNamespace(sender_type=sender, content=content)


# ── 触发条件 ───────────────────────────────────────────


def test_无历史不改写():
    assert _needs_rewrite("那发票呢?", []) is False


def test_长问题不改写():
    """自带完整语境的问题,改写是纯开销。"""
    long_q = "请问电子产品从签收那天开始算保修期是多久,进水之后还能不能继续享受保修?"
    assert _needs_rewrite(long_q, [_msg("user", "x")]) is False


def test_短追问且有历史才改写():
    assert _needs_rewrite("那发票呢?", [_msg("user", "退款多久?")]) is True


def test_空问题不改写():
    assert _needs_rewrite("   ", [_msg("user", "x")]) is False


# ── 历史格式化:兼容 dict 与 ORM 两种形态 ────────────────


def test_格式化_ORM对象形态():
    hist = [
        _msg("user", "退款多久到账?"),
        _msg("ai", "一般 3 到 5 个工作日。"),
        _msg("system", "已转人工"),  # system 不进改写上下文
    ]
    out = _format_history(hist)
    assert "退款多久到账?" in out
    assert "3 到 5 个工作日" in out
    assert "已转人工" not in out


def test_格式化_dict形态():
    hist = [
        {"role": "user", "content": "退款多久到账?"},
        {"role": "assistant", "content": "一般 3 到 5 个工作日。"},
    ]
    out = _format_history(hist)
    assert "退款多久到账?" in out


# ── 降级契约:LLM 失败/输出不合形都用原文 ────────────────


async def test_LLM调用失败降级为原文(monkeypatch):
    async def boom(*a, **kw):
        raise RuntimeError("LLM 不可用")

    monkeypatch.setattr(qr, "chat_non_stream", boom)
    result, used = await rewrite("那发票呢?", [_msg("user", "退款多久?")])
    assert result == "那发票呢?"
    assert used is False


async def test_输出为空降级为原文(monkeypatch):
    async def empty(*a, **kw):
        return "   "

    monkeypatch.setattr(qr, "chat_non_stream", empty)
    result, used = await rewrite("那发票呢?", [_msg("user", "退款多久?")])
    assert result == "那发票呢?"
    assert used is False


async def test_输出过长降级为原文(monkeypatch):
    """模型没遵守"只输出查询",输出了一段解释 —— 不能当查询用。"""

    async def chatty(*a, **kw):
        return "好的,您想问的是发票相关的问题。关于发票,通常来说电子发票会在订单完成后自动发送,您具体想了解哪方面呢?"

    monkeypatch.setattr(qr, "chat_non_stream", chatty)
    result, used = await rewrite("那发票呢?", [_msg("user", "退款多久?")])
    assert result == "那发票呢?"
    assert used is False


async def test_输出带换行降级为原文(monkeypatch):
    """多行输出必然不是单一查询。"""

    async def multiline(*a, **kw):
        return "发票的开具时效\n补充:还有纸质发票"

    monkeypatch.setattr(qr, "chat_non_stream", multiline)
    _result, used = await rewrite("那发票呢?", [_msg("user", "退款多久?")])
    assert used is False


async def test_改写成功返回改写结果(monkeypatch):
    async def good(*a, **kw):
        return "发票的开具时效"

    monkeypatch.setattr(qr, "chat_non_stream", good)
    result, used = await rewrite("那发票呢?", [_msg("user", "退款多久到账?")])
    assert result == "发票的开具时效"
    assert used is True


async def test_改写与原文相同视为未改写(monkeypatch):
    """独立问题被原样返回 —— 正确行为,但不算"改写了"。"""

    async def same(*a, **kw):
        return "退款多久到账?"

    monkeypatch.setattr(qr, "chat_non_stream", same)
    result, used = await rewrite("退款多久到账?", [_msg("user", "别的")])
    assert result == "退款多久到账?"
    assert used is False


async def test_不触发条件时不调用LLM(monkeypatch):
    """无历史/长问题连 LLM 都不该调 —— 改写开销为零。"""
    called = False

    async def should_not_call(*a, **kw):
        nonlocal called
        called = True
        return "x"

    monkeypatch.setattr(qr, "chat_non_stream", should_not_call)

    result, used = await rewrite("这是一个自带完整语境的很长的问题,不需要改写", [])
    assert result.startswith("这是一个")
    assert used is False
    assert called is False


@pytest.mark.parametrize("bad_type", [None, {}, 123])
def test_格式化_健壮性(bad_type):
    """奇怪形态一律格式化成空,由上层降级 —— 不抛异常。"""
    assert _format_history([bad_type]) == ""  # type: ignore[list-item]
