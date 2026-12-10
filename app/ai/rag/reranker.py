"""Cross-Encoder 精排(rerank):本地 ONNX 推理,零外部依赖。

设计对齐蓝图「在线链路第 7 步 Rerank」:
  粗排(向量+关键词 RRF)出候选 → Cross-Encoder 对 (query, chunk) 逐对打分 → 精排 Top-K。

为什么在 RRF 之后而不是替代 RRF:
  Cross-Encoder 看的是全文对,精度高但贵(每对一次前向);
  RRF 是纯排名融合,近乎免费。两级结构 = 廉价召回 + 昂贵精排,
  精排只处理 RRF 已经筛到 ~20 条的候选集,CPU 上几百毫秒。

模型:BAAI/bge-reranker-v2-m3-int8(约 570MB,int8 量化,多语含中文)。
与 embedding 同走 fastembed,同一套模型缓存目录,启动预热方式一致。

原始分数的语义(bge reranker 输出 logit,实测):
  相关对约 +3,不相关对约 -11 —— 区分度强,是「拒答判定」的现成信号。
  因此归一化不用候选内 min-max(那会把不相关的 top1 也拉到 1.0,
  抹掉区分度),而是用**固定的 logit 压缩**:sigmoid 把 (-∞,+∞) 压到
  (0,1),阈值 0 恰好对应 raw=0 —— 分数的绝对语义在任何查询间可比。

降级策略(与 embedding 客户端同款哲学):
  模型加载失败 = 精排不可用,检索退回 RRF 排序。精排是排序增强,
  不是正确性前提 —— 掉了只影响排序质量,不影响召回。
"""

from __future__ import annotations

import asyncio
import logging
import math
from typing import TYPE_CHECKING

from app.ai.rag.config import (
    RERANK_CANDIDATES,
    RERANK_MODEL_NAME,
    RETRIEVAL_TOP_K,
    RRF_RERANK_ALPHA,
)

if TYPE_CHECKING:
    from app.ai.rag.retriever import RetrievedChunk

logger = logging.getLogger(__name__)

#: 全局单例。None = 未初始化或初始化失败(降级态,下次 init 会重试)
_reranker = None

_lock = asyncio.Lock()


async def init_reranker() -> bool:
    """启动时预热 rerank 模型。成功返回 True;失败返回 False(检索降级,不阻塞启动)。

    放到 lifespan 与 embedding 一起预热:首次加载含模型下载(数百 MB),
    不预热的话第一个带检索的请求会卡几分钟。
    失败后不置"永久失败"标记:常见失败原因是下载中断,重启进程(或下次
    init 调用)重试是合理行为,代价只是再等一次加载。
    """
    global _reranker
    if _reranker is not None:
        return True

    async with _lock:
        if _reranker is not None:
            return True
        try:
            # ONNX 推理是 CPU 密集,放线程池避免阻塞事件循环
            _reranker = await asyncio.to_thread(_load_model)
            logger.info("rerank 模型已加载:%s", RERANK_MODEL_NAME)
            return True
        except Exception:
            logger.exception("rerank 模型加载失败,检索将不精排(退回 RRF 排序)")
            return False


def _load_model():
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    return TextCrossEncoder(RERANK_MODEL_NAME, threads=2)


async def close_reranker() -> None:
    """释放模型(进程退出时调用;onnxruntime 会随进程回收,这里主要是显式置空)。"""
    global _reranker
    _reranker = None


def is_rerank_available() -> bool:
    """运行时判断精排是否可用(无需 await)。"""
    return _reranker is not None


def _sigmoid(x: float) -> float:
    """logit → (0,1)。手写避免引入 numpy 依赖做这么小的事。"""
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


async def rerank(
    query: str, chunks: list[RetrievedChunk], top_k: int = RETRIEVAL_TOP_K
) -> list[RetrievedChunk]:
    """对粗排候选精排,返回按融合分排序的 top_k。

    融合分 = α * sigmoid(rerank raw) + (1-α) * 候选内 RRF 归一分。
    不是纯 rerank 分排序的原因:rerank 只见过 (query, chunk) 对,
    不知道双路召回的共识;RRF 分数保留一点"两路都命中"的先验,
    单路极端噪声(一个 chunk 恰好 rerank 分高但两路都没召回共识)时更稳。

    融合分写回 chunk 的 rrf_score 字段,语义变为「0~1 的相关性分」:
    ≈1 强相关(如 0.95),≈0.5 边缘,≪0.5 不相关(如 0.0001)。
    下游(拒答判定/日志/检索预览)可以直接用这个绝对值。

    任何失败(模型未加载/推理异常)都返回 RRF 原序的 top_k —— 精排失败
    不该让检索失败。
    """
    if _reranker is None or not chunks:
        return chunks[:top_k]

    candidates = chunks[:RERANK_CANDIDATES]
    try:
        scores = await asyncio.to_thread(
            list, _reranker.rerank(query, [c.content for c in candidates])
        )
    except Exception:
        logger.warning("精排推理失败,退回 RRF 排序", exc_info=True)
        return chunks[:top_k]

    # rerank 原始 logit → (0,1)。用固定 sigmoid 而非候选内 min-max:
    # 后者会把不相关查询的 top1 也归一到 1.0,抹掉「这批候选其实都不相关」
    # 的信号(实测不相关对 raw≈-11 → sigmoid 后 ≈0.00002,信号完整保留)。
    norm = [_sigmoid(s) for s in scores]

    # RRF 分数归一化(候选内 min-max;粗排共识,只有相对意义,保留原做法)
    rrf_scores = [c.rrf_score for c in candidates]
    rlo, rhi = min(rrf_scores), max(rrf_scores)
    rspan = rhi - rlo
    rnorm = (
        [(s - rlo) / rspan for s in rrf_scores]
        if rspan > 1e-9
        else [0.0] * len(rrf_scores)
    )

    fused = [
        (RRF_RERANK_ALPHA * n + (1 - RRF_RERANK_ALPHA) * r, c)
        for n, r, c in zip(norm, rnorm, candidates, strict=True)
    ]
    fused.sort(key=lambda pair: pair[0], reverse=True)

    ranked = []
    for score, c in fused[:top_k]:
        ranked.append(
            c.__class__(
                chunk_id=c.chunk_id,
                document_id=c.document_id,
                kb_id=c.kb_id,
                file_name=c.file_name,
                content=c.content,
                rrf_score=score,
                vector_distance=c.vector_distance,
                parent_id=c.parent_id,
            )
        )
    return ranked


def is_relevant(score: float) -> bool:
    """融合分是否达到「强相关」阈值。

    上游(ChatService 的空检索判定/拒答)用这个阈值决定「检索到了,
    但检索到的东西其实不相关」是否按空处理。阈值对应 sigmoid(0)=0.5
    再让出 RRF 混合的余量:纯 sigmoid 下 0.5 是 logit=0 的相关/不相关
    分界,混合后 RRF 项最多贡献 (1-α)。
    """
    return score >= RRF_RERANK_ALPHA * 0.5
