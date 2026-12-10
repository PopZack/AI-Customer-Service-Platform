"""召回与排序质量评测:不依赖 LLM,只测检索层(蓝图阶段 8 的 Retrieval Eval)。

与 run_eval.py 的分工:
  - run_eval.py     端到端(检索+生成+faithfulness),依赖 LLM key
  - recall_eval.py  只测检索,秒级重跑,改任何检索参数后先跑这个

指标(蓝图评测指标速查表):
  - Recall@K   正确小节有没有被召回
  - MRR        第一个正确结果排得够不够前
  - NDCG@K     整体排序质量(位置折损)
  - Refusal    拒答题(库外问题)不应检索出高相关内容(用截断法近似)

判定标准与 run_eval.py 一致:期望小节名出现在 chunk.content 里。
这里比 run_eval 多了 MRR/NDCG,是因为 Rerank 改的是"排序"而非"召回" ——
只有 Recall@1 会掩盖 rerank 的收益。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DEBUG", "false")

from app.ai.rag.config import RETRIEVAL_TOP_K
from app.ai.rag.retriever import retrieve
from app.config.settings import get_settings
from app.infrastructure.database.session import async_session_factory
from app.infrastructure.embedding import init_embedding
from app.models.knowledge import Document, DocumentStatus, KnowledgeBase
from app.tasks.document_tasks import process_document

EVAL_DIR = Path(__file__).resolve().parent


def load_cases(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


async def setup_corpus(corpus_text: str) -> tuple[int, int]:
    """建临时库并索引语料(与 run_eval.py 同款流程),返回 (kb_id, doc_id)。"""
    async with async_session_factory() as s:
        kb = KnowledgeBase(name=f"检索评测临时库 {int(time.time())}", status=1)
        s.add(kb)
        await s.commit()
        await s.refresh(kb)
        doc = Document(
            kb_id=kb.id,
            file_name="客服知识库.md",
            file_size=len(corpus_text.encode("utf-8")),
            file_type="md",
            storage_path=None,
            status=DocumentStatus.UPLOADED,
        )
        tmp = Path(get_settings().UPLOAD_DIR) / "recall_eval_corpus.md"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(corpus_text, encoding="utf-8")
        doc.storage_path = str(tmp)
        s.add(doc)
        await s.commit()
        await s.refresh(doc)
        kb_id, doc_id = kb.id, doc.id

    await process_document(doc_id)
    async with async_session_factory() as s:
        doc = await s.get(Document, doc_id)
        if doc.status != DocumentStatus.INDEXED:
            raise RuntimeError(f"语料索引失败: {doc.error_reason}")
    return kb_id, doc_id


async def cleanup(kb_id: int, doc_id: int) -> None:
    from sqlalchemy import delete as sa_delete

    from app.ai.rag.cache import bump_version
    from app.models.knowledge import DocumentChunk

    async with async_session_factory() as s:
        await s.execute(
            sa_delete(DocumentChunk).where(DocumentChunk.document_id == doc_id)
        )
        await s.execute(sa_delete(Document).where(Document.id == doc_id))
        await s.execute(sa_delete(KnowledgeBase).where(KnowledgeBase.id == kb_id))
        await s.commit()
    try:
        Path(get_settings().UPLOAD_DIR, "recall_eval_corpus.md").unlink(missing_ok=True)
    except OSError as e:
        print(f"[warn] 临时文件删除失败(不影响结果): {e}")
    await bump_version()


def _dcg(relevance: list[float]) -> float:
    """DCG:rel_i / log2(i + 2),i 从 0 计。"""
    return sum(rel / math.log2(i + 2) for i, rel in enumerate(relevance))


def compute_metrics(rows: list[dict]) -> None:
    """打印汇总表:Recall@K / MRR / NDCG@K,知识题与拒答题分开。"""
    k = rows[0]["_k"] if rows else RETRIEVAL_TOP_K
    kn = [r for r in rows if r["_expect"]]
    neg = [r for r in rows if not r["_expect"]]

    n = len(kn)
    if n:
        r1 = sum(1 for r in kn if r["_hit_rank"] == 0)
        rk = sum(1 for r in kn if r["_hit_rank"] is not None)
        mrr = (
            sum(1.0 / (r["_hit_rank"] + 1) for r in kn if r["_hit_rank"] is not None)
            / n
        )
        ndcg = sum(r["_ndcg"] for r in kn) / n
        print(f"\n{'─' * 62}\n检索指标(知识题 {n} 条, k={k})\n{'─' * 62}")
        print(f"Recall@1    {r1}/{n} = {r1 / n:.0%}")
        print(f"Recall@{k}    {rk}/{n} = {rk / n:.0%}")
        print(f"MRR         {mrr:.3f}")
        print(f"NDCG@{k}    {ndcg:.3f}")

    if neg:
        # 拒答题的理想表现是"检索不到任何强相关内容":
        # 精排相关性过滤后 relevant=0 才是生产链路实际拼进 context 的块数
        noisy = sum(1 for r in neg if r["_relevant"] > 0)
        print(f"\n拒答题 {len(neg)} 条:过滤后仍判定相关 {noisy} 条(应为 0)")
        if noisy:
            for r in neg:
                if r["_relevant"] > 0:
                    print(f"  ⚠️ #{r['id']} {r['question'][:30]} 相关块 {r['_relevant']}/{r['_chunks']}")

    print(f"\n{'ID':>3} {'命中rank':^8} {'NDCG':^6}  问题")
    for r in rows:
        rank = "—" if r["_hit_rank"] is None else r["_hit_rank"] + 1
        expect = r["_expect"] or "(拒答题)"
        print(
            f"{r['id']:>3} {rank!s:^8} {r['_ndcg']:^6.3f}  {r['question'][:30]}  [{expect}]"
        )


async def main() -> None:
    cases = load_cases(EVAL_DIR / "rag_eval_set.json")
    corpus = (EVAL_DIR / "corpus.md").read_text(encoding="utf-8")
    k = RETRIEVAL_TOP_K

    print("=== 检索质量评测(无 LLM)===")
    await init_embedding()
    # 精排是检索链路的一部分,必须同样初始化,否则测的是"降级态"指标
    from app.ai.rag.reranker import init_reranker

    if not await init_reranker():
        print("⚠️ rerank 模型加载失败,以下指标为降级态(RRF 排序)")
    kb_id, doc_id = await setup_corpus(corpus)
    print(f"临时知识库 #{kb_id} 就绪\n")

    rows: list[dict] = []
    try:
        for c in cases:
            expect = c["expect_section"]
            async with async_session_factory() as s:
                chunks = await retrieve(s, c["question"], kb_ids=[kb_id], top_k=k)

            # 精排相关性:生产链路(ChatService/executor)会过滤掉不相关块,
            # 评测必须按同口径统计,否则测的是「不过滤」的行为。
            from app.ai.rag.reranker import is_relevant

            relevant = [ch for ch in chunks if is_relevant(ch.rrf_score)]

            hit_rank = None
            if expect:
                for i, ch in enumerate(relevant):
                    if expect in ch.content:
                        hit_rank = i
                        break

            # NDCG:命中位=1,其余=0(二值相关性,单目标小节)。在 relevant 上算:
            # 不相关块被过滤掉正是排序质量的一部分(拒答题的理想 NDCG 就是 0)。
            relevance = [
                1.0 if (expect and expect in ch.content) else 0.0 for ch in relevant
            ]
            ideal = sorted(relevance, reverse=True)
            ndcg = (_dcg(relevance) / _dcg(ideal)) if _dcg(ideal) > 0 else 0.0

            rows.append(
                {
                    "id": c["id"],
                    "question": c["question"],
                    "_expect": expect,
                    "_hit_rank": hit_rank,
                    "_ndcg": ndcg,
                    "_chunks": len(chunks),
                    "_relevant": len(relevant),
                    "_k": k,
                }
            )
    finally:
        await cleanup(kb_id, doc_id)

    compute_metrics(rows)


if __name__ == "__main__":
    asyncio.run(main())
