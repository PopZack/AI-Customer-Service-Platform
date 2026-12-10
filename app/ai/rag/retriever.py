"""混合检索:向量 + 关键词两路召回,RRF 融合(第 14 阶段 M1)。

为什么混合:纯向量检索对"精确术语/型号/编号"类查询不稳(语义近邻≠字面命中),
纯关键词对"换个说法"的查询不稳。两路互补,RRF(Reciprocal Rank Fusion)
只依赖排名而非分数,天然规避两路分数量纲不可比的问题。

关键词路:中文没有默认分词器(需 zhparser),这里用**字符二元组(bigram)匹配**:
把查询切成 bigram,统计块内容命中的 bigram 数作为得分。对客服场景的
短查询(3~15 字)足够鲁棒,且能被 pg_trgm GIN 索引加速。
"""

import logging
import math
import re
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.rag.cache import get_cached, set_cached
from app.ai.rag.config import (
    RERANK_CANDIDATES,
    RETRIEVAL_CANDIDATES,
    RETRIEVAL_TOP_K,
    RRF_K,
)
from app.ai.rag.vector_store import vector_store
from app.infrastructure.embedding import embed_query
from app.models.knowledge import DocumentChunk

logger = logging.getLogger(__name__)

# 仅保留中日韩文字、字母、数字;bigram 在这些字符内滑动
_TERM_CHARS = re.compile(r"[\u4e00-\u9fff\uf900-\ufaffa-zA-Z0-9]+")
_ASCII_WORD = re.compile(r"[a-zA-Z0-9]+")

# 关键词路最多用的 bigram 数(防止长查询生成几十个 ILIKE 拖垮查询)
_MAX_KEYWORD_TERMS = 8


@dataclass
class RetrievedChunk:
    """检索命中的一个块。"""

    chunk_id: int
    document_id: int
    kb_id: int | None
    file_name: str
    content: str
    rrf_score: float
    vector_distance: float | None = None  # 向量路命中时才有
    #: 命中块的父块 ID(两级切块;None = 旧数据或父块本身)
    parent_id: int | None = None


def _build_keyword_terms(query: str) -> list[str]:
    """从查询中提取检索词:ASCII 单词整体保留,中文按 bigram 切。"""
    terms: list[str] = []
    for seg in _TERM_CHARS.findall(query):
        if _ASCII_WORD.fullmatch(seg):
            if seg.lower() not in [t.lower() for t in terms]:
                terms.append(seg)
            continue
        for i in range(len(seg) - 1):
            bg = seg[i : i + 2]
            if bg not in terms:
                terms.append(bg)
    # 查询太短切不出 bigram(如单字"退"),退化为整串
    if not terms and query.strip():
        terms = [query.strip()]
    return terms[:_MAX_KEYWORD_TERMS]


async def _keyword_search(
    session: AsyncSession, query: str, kb_ids: list[int] | None, limit: int
) -> list[dict]:
    """关键词路:bigram 词项 + BM25 打分排序(Wave1)。

    从「ILIKE 命中计数」升级为 BM25 的动机:计数排序把高频 bigram(如
    "退款",语料里 9/31 块都含)与稀有 bigram(如"退货",1/31)算同分,
    恰好抹掉了区分力最强的信号 —— 实测标准 BM25 IDF 下"退货"的权重
    是"退款"的 3.5 倍,而这正是"退换货流程"该压过"退款时效"的依据。

    工程取舍:
    - 仍在 SQL 内完成。df(文档频率)与语料统计各用**一次**查询
      (VALUES 连接 / 聚合),再作为参数代入主查询打分表达式 ——
      不用相关子查询,避免对每个候选块重算 count。
    - tf(词频)取 bigram 在块内的出现次数:
      (char_length(content) - char_length(replace(...))) / 词长。
      ILIKE 只判存在;这个近似在候选规模(≤20 条)下成本可忽略。
    - BM25 参数 k1=1.2 / b=0.75(经典默认);IDF 用标准公式(无 +1
      平滑,df>N/2 时可为负 —— 意为"词太常见,命中反而轻微降分")。
    """
    terms = _build_keyword_terms(query)
    if not terms:
        return []

    params: dict = {"top_k": limit}
    conditions = []
    score_expr = []

    kb_filter = ""
    if kb_ids:
        placeholders = ",".join(f":kb{i}" for i in range(len(kb_ids)))
        kb_filter = f"AND d.kb_id IN ({placeholders})"
        for i, kb_id in enumerate(kb_ids):
            params[f"kb{i}"] = kb_id

    for i, t in enumerate(terms):
        key = f"g{i}"
        raw_key = f"w{i}"
        # 同一词项两个参数:ILIKE 用 % 包裹的模式,replace/tf 用裸词
        # (带 % 的 replace 永远匹配不上,tf 会算成 0)
        params[key] = f"%{t}%"
        params[raw_key] = t
        conditions.append(f"dc.content ILIKE :{key}")
        # tf:块内出现次数 ≈ (原长 - 替换掉该词后的长) / 词长
        # ::float 必不可少:char_length 是 int,PG 的 int/int 是截断除法,
        # 不转型的话整个 BM25 表达式都会按整数算(实测分数全是 0 或 2)
        tf_expr = (
            f"((char_length(dc.content) - char_length(replace(dc.content, :{raw_key}, '')))"
            f"::float / NULLIF(char_length(:{raw_key}), 0))"
        )
        # BM25 单项:IDF * tf*(k1+1) / (k1*(1-b+b*len/avg) + tf)
        # 类型:tf_expr 已 ::float,avglen 绑定 float 值 —— PG 的 int/int
        # 是截断除法,任一环节落回整型整个分数都会被截成 0/1/2
        score_expr.append(
            f":idf{i} * ( ({tf_expr}) * (:k1 + 1) ) / "
            f"( :k1 * (1 - :b + :b * char_length(dc.content) / :avglen) + ({tf_expr}) )"
        )

    # ── 语料统计(与主查询同口径:status=4 + kb 过滤)──
    # df 语义是"检索范围内多少块含该词",kb 隔离时全库频率会污染本库 IDF。
    kb_params = {k: v for k, v in params.items() if k.startswith("kb")}
    stats_sql = f"""
        SELECT count(*) AS total_chunks,
               COALESCE(avg(char_length(dc.content)), 1.0) AS avg_len
        FROM document_chunk dc
        JOIN document d ON d.id = dc.document_id
        WHERE d.status = 4 AND d.is_current {kb_filter}
    """
    stats = (await session.execute(text(stats_sql), kb_params)).fetchone()
    total_chunks = max(stats.total_chunks, 1)
    avg_len = float(stats.avg_len or 1.0)

    # 每个词项的 df,一次往返(VALUES 行与 chunk 连接做 count)。
    # idx 直接内联(循环计数,非用户输入):SQLAlchemy 的 text() 对
    # 同名绑定参数出现两次的写法会解析失败,内联规避这一坑。
    values_rows = ", ".join(f"({i}, :p{i})" for i in range(len(terms)))
    df_sql = f"""
        SELECT t.idx, count(dc.id) AS df
        FROM (VALUES {values_rows}) AS t(idx, pat)
        LEFT JOIN document_chunk dc ON dc.content ILIKE t.pat
        JOIN document d ON d.id = dc.document_id AND d.status = 4 AND d.is_current {kb_filter}
        GROUP BY t.idx
    """
    df_params = {f"p{i}": f"%{t}%" for i, t in enumerate(terms)}
    df_params.update(kb_params)
    df_rows = (await session.execute(text(df_sql), df_params)).fetchall()
    df_by_idx = {r.idx: r.df for r in df_rows}

    for i in range(len(terms)):
        df = min(df_by_idx.get(i, 0), total_chunks)
        # df=0:ILIKE 条件保证该项不命中任何行,IDF 值不会被用到,置 1 防除零
        params[f"idf{i}"] = (
            math.log((total_chunks - df + 0.5) / (df + 0.5)) if df > 0 else 1.0
        )
    params["k1"] = 1.2
    params["b"] = 0.75
    params["avglen"] = avg_len

    sql = f"""
        SELECT dc.id AS chunk_id,
               dc.content AS content,
               dc.document_id AS document_id,
               dc.parent_id AS parent_id,
               d.file_name AS file_name,
               d.kb_id AS kb_id,
               ({" + ".join(score_expr)}) AS matched
        FROM document_chunk dc
        JOIN document d ON d.id = dc.document_id
        WHERE d.status = 4 AND d.is_current
          AND EXISTS (SELECT 1 FROM document_chunk c2 WHERE c2.parent_id = dc.id) = FALSE
          AND ({" OR ".join(conditions)})
          {kb_filter}
        ORDER BY matched DESC, dc.id ASC
        LIMIT :top_k
    """
    # EXISTS 排除父块:两级切块后父块有内容会命中 BM25,但父块是上下文
    # 单元不是检索单元。用「有子块引用」而非 parent_id IS NULL 判定:
    # 旧数据(Wave2 前)的块 parent_id 也是 NULL,但它们没有子块 ——
    # EXISTS 判定让旧数据照常可检索,不需要回填迁移。
    result = await session.execute(text(sql), params)
    return [dict(row._mapping) for row in result.fetchall()]


def _rrf_fuse(rankings: list[list[int]], k: int = RRF_K) -> dict[int, float]:
    """Reciprocal Rank Fusion:score = Σ 1/(k + rank)。rank 从 1 计。"""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, chunk_id in enumerate(ranking, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
    return scores


async def retrieve(
    session: AsyncSession,
    query: str,
    kb_ids: list[int] | None = None,
    top_k: int = RETRIEVAL_TOP_K,
) -> list[RetrievedChunk]:
    """混合检索主入口:向量 + 关键词 → RRF → **精排** → top_k。

    链路对齐蓝图「在线 RAG 服务」:两路召回 → RRF 融合(粗排)→
    Cross-Encoder 精排(在线第 7 步)→ 权限/预算裁剪(上层)。

    精排刻意放在**缓存写入之前**:缓存的是最终排序结果,精排若放在
    缓存命中之后,同一查询第一次(未命中,精排)和第二次(命中,直出)
    会给出不同排序 —— 缓存语义就不一致了。

    外层套了 Redis 结果缓存(Phase 20):相同查询直接回上次结果,
    跳过 embedding 推理、双路 SQL 与精排。只缓存非空结果,Redis 不可用时
    退化为直查 —— 缓存是提速,不是正确性前提。

    任何一路失败(如 embedding 模型未加载)不致命:降级为另一路的结果。
    精排模型不可用同样降级:退回 RRF 排序(见 reranker 模块)。
    两路都空则返回空列表(调用方据此走"无知识"分支)。
    """
    cached = await get_cached(query, kb_ids, top_k)
    if cached is not None:
        logger.debug("检索缓存命中: %s", query[:40])
        return cached

    results = await _retrieve_uncached(session, query, kb_ids, top_k)
    await set_cached(query, kb_ids, top_k, results)
    return results


async def _retrieve_uncached(
    session: AsyncSession,
    query: str,
    kb_ids: list[int] | None,
    top_k: int,
) -> list[RetrievedChunk]:
    """真正的混合检索(无缓存版):两路召回 → RRF 粗排 → Cross-Encoder 精排。"""
    results = await _retrieve_rrf(session, query, kb_ids, top_k)

    # 精排:模型不可用时内部降级为原序返回(不抛异常)
    if results:
        from app.ai.rag.reranker import (
            rerank,  # 局部导入:retriever 与 reranker 互相引用,顶层会循环
        )

        results = await rerank(query, results, top_k=top_k)
    return results


async def _retrieve_rrf(
    session: AsyncSession,
    query: str,
    kb_ids: list[int] | None,
    top_k: int,
) -> list[RetrievedChunk]:
    """两路召回 + RRF 融合(无缓存、无精排版)。

    拆出这一层:精排的候选集需要比 top_k 宽(RERANK_CANDIDATES),
    RRF 的截取数由精排参数决定,不该散落在两处。
    """
    details: dict[int, dict] = {}
    rankings: list[list[int]] = []

    # ── 向量路 ──
    try:
        qvec = await embed_query(query)
        vec_rows = await vector_store.search(
            session, qvec, RETRIEVAL_CANDIDATES, kb_ids
        )
        if vec_rows:
            rankings.append([r["chunk_id"] for r in vec_rows])
            for r in vec_rows:
                details[r["chunk_id"]] = r
    except Exception:
        # 向量路属于增强能力,失败要让关键词路继续跑,不能把整个聊天打断。
        # 常见原因:embedding 模型未加载、向量列不存在。
        # 这里刻意降级而非抛出:检索降级 ≠ 聊天不可用。
        logger.warning("向量检索失败,本轮降级为纯关键词检索", exc_info=True)

    # ── 关键词路 ──
    kw_rows = await _keyword_search(session, query, kb_ids, RETRIEVAL_CANDIDATES)
    if kw_rows:
        rankings.append([r["chunk_id"] for r in kw_rows])
        for r in kw_rows:
            details.setdefault(r["chunk_id"], r)

    if not rankings:
        return []

    fused = _rrf_fuse(rankings)
    # 粗排截取数:精排候选要宽于 top_k(精排的作用就是在更宽的候选里重排),
    # 精排不可用时 rerank 内部按 top_k 截取,多取的候选只是白算分,无害。
    take = max(top_k, RERANK_CANDIDATES)
    top_ids = sorted(fused, key=lambda cid: fused[cid], reverse=True)[:take]

    results: list[RetrievedChunk] = []
    for cid in top_ids:
        d = details[cid]
        results.append(
            RetrievedChunk(
                chunk_id=cid,
                document_id=d["document_id"],
                kb_id=d["kb_id"],
                file_name=d["file_name"],
                content=d["content"],
                rrf_score=fused[cid],
                vector_distance=d.get("distance"),
                parent_id=d.get("parent_id"),
            )
        )
    return results


async def expand_to_parents(
    session: AsyncSession, chunks: list[RetrievedChunk]
) -> list[RetrievedChunk]:
    """Parent Expansion(蓝图 Context Assembly 第一步):命中子块 → 展开父块。

    规则:
    - 同一父块的多个子块命中,只保留**一个**(父块是上下文单元,
      重复展开纯属浪费预算)
    - 保留的分数取该父块下所有命中子块的**最大分**(排序用最强信号)
    - 无 parent_id 的块(Wave2 前旧数据 / 检索预览等无父子场景)原样保留
    - 父块内容从 DB 读;读不到(并发删除等)降级回子块内容 —— 展开是
      增强,不是正确性前提
    """
    if not chunks:
        return []

    parent_ids = sorted({c.parent_id for c in chunks if c.parent_id})
    parents_by_id: dict[int, str] = {}
    if parent_ids:
        rows = await session.execute(
            select(DocumentChunk.id, DocumentChunk.content).where(
                DocumentChunk.id.in_(parent_ids)
            )
        )
        parents_by_id = {r.id: r.content for r in rows.all()}

    # 按父块分组;group_key 用 chunk_id(子块本身)或父块 id
    groups: dict[int, list[RetrievedChunk]] = {}
    for c in chunks:
        key = c.parent_id or c.chunk_id
        groups.setdefault(key, []).append(c)

    expanded: list[RetrievedChunk] = []
    for key, group in groups.items():
        best = max(group, key=lambda c: c.rrf_score)
        if best.parent_id is None:
            expanded.append(best)
            continue
        content = parents_by_id.get(best.parent_id)
        if content is None:
            # 父块读不到:降级用命中子块的内容(不是丢掉证据)
            expanded.append(best)
        else:
            expanded.append(
                best.__class__(
                    chunk_id=best.chunk_id,
                    document_id=best.document_id,
                    kb_id=best.kb_id,
                    file_name=best.file_name,
                    content=content,
                    rrf_score=best.rrf_score,
                    vector_distance=best.vector_distance,
                    parent_id=best.parent_id,
                )
            )
    # 保持按最强信号排序(组内取最大分后,组间顺序仍按分数)
    expanded.sort(key=lambda c: c.rrf_score, reverse=True)
    return expanded


def build_context_block(chunks: list[RetrievedChunk], max_chars: int) -> str:
    """把检索结果(建议已做 parent 展开)编排成喂给 LLM 的参考资料块。

    蓝图 Context Assembly 的裁剪策略:按相关分降序填充,预算耗尽时
    尾部**截断而非丢弃整块**(低相关的长块挤掉高相关的短块,是旧版
    顺序遍历的缺陷);头部块(最相关证据)永远完整进上下文。
    编号 [i] 与引用标注对应,由调用方(③ Citation 验证)使用。
    """
    # 相关分降序:确保预算先花在最强证据上
    ordered = sorted(chunks, key=lambda c: c.rrf_score, reverse=True)

    parts: list[str] = []
    used = 0
    for i, c in enumerate(ordered, start=1):
        snippet = c.content
        remain = max_chars - used
        if remain <= 100:  # 剩余空间放不下有意义的内容就停
            break
        if len(snippet) > remain:
            snippet = snippet[:remain] + "…"
        parts.append(f"[{i}] (来源: {c.file_name})\n{snippet}")
        used += len(snippet) + len(c.file_name) + 16
    return "\n\n".join(parts)
