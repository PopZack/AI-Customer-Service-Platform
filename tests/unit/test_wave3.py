"""Wave3 的单元测试:ACL 判定、文档版本语义、Trace 输出契约。

ACL 的"过滤生效"由集成测试覆盖(真实角色绑定);本文件测
纯函数行为(trace 输出格式、版本语义的边界)。
"""

import logging

from app.ai.rag.trace import summarize, trace_answer, trace_retrieval


# ── Trace 输出契约 ─────────────────────────────────────


def test_检索trace_字段齐全(caplog):
    """trace_retrieval 输出一条结构化 INFO,字段可被日志系统索引。"""
    with caplog.at_level(logging.INFO, logger="app.ai.rag.trace"):
        trace_retrieval(
            conversation_id=42,
            query="退款多久",
            rewritten=True,
            retrieved=6,
            relevant=3,
            expanded=2,
        )
    rec = next(r for r in caplog.records if "rag_trace" in r.message)
    msg = rec.getMessage()
    assert "conversation_id=42" in msg
    assert "rewritten=True" in msg
    assert "retrieved=6" in msg
    assert "relevant=3" in msg
    assert "expanded=2" in msg
    assert "query='退款多久'" in msg


def test_回答trace_引用统计(caplog):
    with caplog.at_level(logging.INFO, logger="app.ai.rag.trace"):
        trace_answer(conversation_id=7, answer="退款 3 天[1] 发票 24h[2]", n_refs=3)
    rec = next(r for r in caplog.records if "rag_answer_trace" in r.message)
    msg = rec.getMessage()
    assert "n_refs=3" in msg
    assert "citations=[1, 2]" in msg


def test_回答trace_有资料零引用告警(caplog):
    """n_refs>0 但回答零引用 → WARNING(抽查 faithfulness 的优先对象)。"""
    with caplog.at_level(logging.WARNING, logger="app.ai.rag.trace"):
        trace_answer(conversation_id=7, answer="普通回答没有引用", n_refs=5)
    warn = next(
        r for r in caplog.records if "rag_no_citation" in r.getMessage()
    )
    assert warn.levelno == logging.WARNING


def test_块摘要():
    from types import SimpleNamespace

    chunks = [
        SimpleNamespace(chunk_id=i, rrf_score=0.9 - i * 0.1) for i in range(10)
    ]
    s = summarize(chunks)
    # 最多 8 个,格式 chunk_id:分数
    assert s.count(",") == 7
    assert s.startswith("0:0.900")
