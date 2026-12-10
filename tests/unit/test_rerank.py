"""Wave1 精排(rerank)的单元测试:归一化语义、相关性阈值、降级行为。

精排的「排序质量」由 evals/recall_eval.py 用真实模型回归(集成口径);
本文件只测**不依赖模型加载**的纯逻辑 —— 这也是 CI 上没有 GPU/大模型
也能守住的行为契约。
"""

from app.ai.rag.config import RRF_RERANK_ALPHA
from app.ai.rag.reranker import _sigmoid, is_relevant
from app.ai.rag.retriever import RetrievedChunk


def _chunk(cid: int, content: str, score: float) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=cid,
        document_id=1,
        kb_id=None,
        file_name="test.md",
        content=content,
        rrf_score=score,
    )


# ── sigmoid 归一化:分数的绝对语义 ───────────────────────


def test_sigmoid_把_logit_压到_0_1():
    """实测相关性分布:相关对 ≈ +3,不相关对 ≈ -11。阈值 0 → 0.5 恰是分界。"""
    assert _sigmoid(0.0) == 0.5
    assert _sigmoid(3.0) > 0.95
    assert _sigmoid(-11.0) < 0.0001
    # 大负数不溢出(math.exp(-x) 的溢出路径必须走 e/(1+e) 分支)
    assert _sigmoid(-1000.0) == 0.0
    assert _sigmoid(1000.0) == 1.0


def test_is_relevant_阈值语义():
    """阈值 = α * 0.5:纯 sigmoid 的相关/不相关分界,扣除 RRF 混合的余量。"""
    threshold = RRF_RERANK_ALPHA * 0.5
    assert is_relevant(threshold) is True
    assert is_relevant(threshold - 1e-9) is False
    # 相关块(融合分接近 1)与不相关块(接近 0)应被明确分开
    assert is_relevant(0.9) is True
    assert is_relevant(0.01) is False


# ── 降级:模型未加载时的行为契约 ─────────────────────────


async def test_rerank_模型未加载时原样返回(monkeypatch):
    """精排不可用 = 降级为 RRF 原序截取,不抛异常、不改分数。

    这是生产语义:rerank 模型加载失败时检索照常工作(只是没有精排)。
    用 monkeypatch 置空而非断言为空:全量跑测试时集成夹具可能已加载
    真模型,同进程共享模块级单例,断言 None 会顺序依赖。
    """
    import app.ai.rag.reranker as m

    monkeypatch.setattr(m, "_reranker", None)
    chunks = [_chunk(i, f"内容{i}", 0.1 - i * 0.01) for i in range(5)]

    out = await m.rerank("查询", chunks, top_k=3)

    assert out == chunks[:3], "降级态应返回 RRF 原序的前 top_k"


async def test_rerank_空候选直接返回():
    import app.ai.rag.reranker as m

    out = await m.rerank("查询", [], top_k=3)
    assert out == []


# ── 融合分语义:写回 rrf_score 字段 ──────────────────────


async def test_rerank_融合分写入_rrf_score_字段(monkeypatch):
    """精排后 chunk.rrf_score 变为 0~1 的融合相关分,下游统一从这一个字段读。"""
    import asyncio

    import app.ai.rag.reranker as m

    class FakeEncoder:
        def rerank(self, query, documents):
            # 相关 / 边缘 / 不相关 三档
            return iter([3.0, 0.0, -11.0])

    async def fake_thread(fn, *a, **kw):
        return fn(*a, **kw)

    monkeypatch.setattr(m, "_reranker", FakeEncoder())
    # asyncio.to_thread 走线程池会真开线程,单测里替换为直调
    monkeypatch.setattr(asyncio, "to_thread", fake_thread)

    chunks = [_chunk(i, f"内容{i}", 0.03) for i in range(3)]
    out = await m.rerank("查询", chunks, top_k=3)

    assert len(out) == 3
    # 相关块排第一,分数最高
    assert out[0].content == "内容0"
    assert out[0].rrf_score > out[1].rrf_score > out[2].rrf_score
    # 不相关块的融合分接近 0(不是被归一化拉高)
    assert out[2].rrf_score < 0.05
    # 字段类型不变,下游反序列化(检索缓存)不感知
    assert all(0.0 <= c.rrf_score <= 1.0 for c in out)
