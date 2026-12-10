"""检索链路 Trace(Wave3):一轮回答经历了什么,留下可归因的记录。

蓝图「Trace & Observability:Log / Metric / Trace」的落地面:
  一次请求 → (query 改写?) → 检索 N 块 → 精排 M 块相关 → 展开 P 父块
  → 引用 [n] → 回答

设计(刻意轻量,零新依赖):
  - 不建 trace 表、不引 OpenTelemetry:当前规模的失败归因
    (哪一步丢了证据)只需要**结构化日志**,一条 WARNING/INFO
    带 request_id 就能从日志流里捞出一轮的完整轨迹
  - 结构化字段而非自由文本:trace(query=..., retrieved=[...]) 输出
    key=value,可以被日志系统(JSON formatter)直接索引
  - 记录点收敛在 ChatService._build_system_prompt 与收尾 ——
    检索内部的细节(两路各命中多少)由 retriever 自己 debug 级日志补

为什么现在做:Wave1 的精排过滤 + Wave2 的父块展开都引入了
「检索到了但没进上下文」的分支 —— 检索层说命中 6 块,上下文却为空,
不看 trace 无从解释。这就是失败归因的刚需时刻。
"""

from __future__ import annotations

import logging
from typing import Any

from app.ai.rag.citation import extract_citations

logger = logging.getLogger(__name__)


def trace_retrieval(
    conversation_id: int,
    query: str,
    rewritten: bool,
    retrieved: int,
    relevant: int,
    expanded: int,
    is_cache_hit: bool = False,
) -> None:
    """记录检索链路的关键计数(一条结构化 INFO)。

    各字段含义:
    - retrieved:两路召回 + RRF 后的原始命中数
    - relevant:精排相关性过滤后(is_relevant)的数量 —— 与 retrieved
      的差值 = 被判定不相关的噪声量
    - expanded:父块展开后的上下文条目数(与 relevant 的差值 =
      同父块合并的次数)
    - is_cache_hit:本轮检索是否直接命中缓存(跳过了全部计算)
    """
    logger.info(
        "rag_trace conversation_id=%s rewritten=%s retrieved=%s relevant=%s "
        "expanded=%s cache_hit=%s query=%r",
        conversation_id,
        rewritten,
        retrieved,
        relevant,
        expanded,
        is_cache_hit,
        query[:60],
    )


def trace_answer(
    conversation_id: int,
    answer: str,
    n_refs: int,
) -> None:
    """记录一轮回答的引用情况。

    - citations:回答里 [n] 标注的编号列表
    - n_refs:上下文实际提供的资料条数
    引用数远小于资料数(如 5 条资料 0 引用)= 模型没有基于证据作答,
    这是 faithfulness 抽查的优先对象;引用空 + n_refs>0 同样可疑。
    """
    cites = extract_citations(answer)
    logger.info(
        "rag_answer_trace conversation_id=%s n_refs=%s citations=%s answer_len=%s",
        conversation_id,
        n_refs,
        cites[:10],
        len(answer),
    )
    if n_refs > 0 and not cites:
        logger.warning(
            "rag_no_citation conversation_id=%s n_refs=%s —— 有资料却零引用,"
            "回答可能未基于证据(抽查 faithfulness 的优先对象)",
            conversation_id,
            n_refs,
        )


def summarize(chunks: list[Any]) -> str:
    """块的紧凑摘要(trace 调试输出用):chunk_id:分数 的列表。"""
    return ",".join(f"{c.chunk_id}:{c.rrf_score:.3f}" for c in chunks[:8])
