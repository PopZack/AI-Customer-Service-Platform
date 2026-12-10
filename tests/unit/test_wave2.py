"""Wave2 的单元测试:Parent-Child 切块、Context Assembly、Citation 验证。

与 evals 层的分工:切块与展开的「效果」(检索命中、上下文完整)由
集成/评测验证;本文件测确定性的结构契约。
"""

from types import SimpleNamespace

from app.ai.rag.chunker import split_text_parent_child
from app.ai.rag.citation import citation_stats, extract_citations, validate_citations
from app.ai.rag.retriever import build_context_block, expand_to_parents

# ── Parent-Child 切块 ──────────────────────────────────


def test_父子切块_小节为父_不跨小节():
    doc = "# 政策\n\n## 退款\n\n三天内退。\n\n## 发票\n\n24 小时内开。"
    parents = split_text_parent_child(doc)
    assert len(parents) == 2
    assert parents[0].heading == "退款"
    assert parents[1].heading == "发票"
    # 每个父块的内容只含本小节
    assert "三天内退" in parents[0].content
    assert "发票" not in parents[0].content
    # 短小节单子块;子块内容含标题前缀
    assert len(parents[0].children) == 1
    assert parents[0].children[0].startswith("退款")


def test_父子切块_空输入():
    assert split_text_parent_child("") == []
    assert split_text_parent_child("   \n\n  ") == []


def test_父子切块_无标题文档():
    """无标题纯文本:合并为父块(不按空行碎成 N 块),长文切出多个子块。"""
    doc = "第一段内容。\n\n第二段内容。" * 50  # ~700 字
    parents = split_text_parent_child(doc)
    # 无标题 → 连续段合并成一个父块(空行分段不产生 50 个父块)
    assert len(parents) == 1
    assert parents[0].heading == ""
    # 子块边界:CHUNK_SIZE=480 内的段是单子块;超 MAX_CHUNK_CHARS(1200)
    # 才按句边界多段。这里验证单父块下的子块数符合设计边界。
    assert len(parents[0].children) >= 1

    # 超长无标题文档(> 1200)→ 句边界切分,子块变多
    long_doc = "这是一段很长的无标题文本。" * 200  # ~3000 字
    long_parents = split_text_parent_child(long_doc)
    assert len(long_parents) >= 1
    assert len(long_parents[0].children) >= 2, "超过 MAX_CHUNK_CHARS 的文本应切出多个子块"


# ── Context Assembly ───────────────────────────────────


def _chunk(cid: int, content: str, score: float, parent: int | None = None):
    from app.ai.rag.retriever import RetrievedChunk

    return RetrievedChunk(
        chunk_id=cid,
        document_id=1,
        kb_id=None,
        file_name="t.md",
        content=content,
        rrf_score=score,
        parent_id=parent,
    )


async def test_父块展开_同父去重取最大分(monkeypatch):
    """同一父块的多个子块命中 → 只展开一次,分数取最强信号。"""

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class FakeSession:
        async def execute(self, stmt):
            # 只返回父块 100 的内容
            return FakeResult([SimpleNamespace(id=100, content="整节内容(父)")])

    chunks = [
        _chunk(11, "子块A", 0.6, parent=100),
        _chunk(12, "子块B", 0.9, parent=100),  # 同父,分更高
        _chunk(13, "无父旧块", 0.3, parent=None),
    ]
    out = await expand_to_parents(FakeSession(), chunks)

    # 同父两个子块 → 一条(父块内容);无父块原样
    assert len(out) == 2
    parent_entry = next(c for c in out if c.parent_id == 100)
    assert parent_entry.content == "整节内容(父)"
    assert parent_entry.rrf_score == 0.9, "分数应取该父块下最强子块"
    # 降序排序
    assert out[0].rrf_score >= out[1].rrf_score


async def test_父块展开_父块读不到降级用子块(monkeypatch):
    class FakeResult:
        def all(self):
            return []  # 父块已被删

    class FakeSession:
        async def execute(self, stmt):
            return FakeResult()

    chunks = [_chunk(11, "子块内容", 0.8, parent=999)]
    out = await expand_to_parents(FakeSession(), chunks)
    assert len(out) == 1
    assert out[0].content == "子块内容", "父块读不到应降级,而不是丢证据"


def test_上下文组装_按相关分降序填充():
    """预算裁剪先花在最强证据上 —— 高分块永远完整,低分块才被截断。"""
    chunks = [
        _chunk(1, "A" * 200, 0.2),  # 低分长块
        _chunk(2, "B" * 100, 0.9),  # 高分短块
    ]
    # 预算 230:高分块(100)完整进入后,低分块(200)被截断进 ~100 字
    ctx = build_context_block(chunks, max_chars=230)
    # 高分块先进(编号 [1])且完整;低分块(编号 [2])被截断,带省略号
    assert ctx.startswith("[1]")
    assert "B" * 100 in ctx, "最相关的证据必须完整进上下文"
    assert "A" * 99 in ctx, "低相关长块应截断进入(而非整块丢弃)"
    assert ctx.rstrip().endswith("…"), "截断块应有省略号标记"


def test_上下文组装_编号与来源():
    chunks = [_chunk(1, "内容一", 0.5), _chunk(2, "内容二", 0.7)]
    ctx = build_context_block(chunks, max_chars=4000)
    assert "[1]" in ctx and "[2]" in ctx
    assert "t.md" in ctx


# ── Citation 验证 ──────────────────────────────────────


def test_引用提取_半角全角都认():
    text = "退款 3 天[1],发票 24 小时【2】,保修 12 个月[3]"
    assert extract_citations(text) == [1, 2, 3]


def test_合法引用保留():
    answer = "退款一般 3 到 5 个工作日到账[1]。电子发票 24 小时发送[2]。"
    assert validate_citations(answer, 3) == answer


def test_超界引用被剥除():
    answer = "退款 3 天[1]。详见第 7 条[7]。"
    cleaned = validate_citations(answer, 3)
    assert "[1]" in cleaned
    assert "[7]" not in cleaned
    assert "详见第 7 条。" in cleaned, "剥除标注但保留正文"


def test_无资料时任何引用都是编造():
    answer = "根据资料[2]……"
    assert validate_citations(answer, 0) == "根据资料……"


def test_引用统计():
    stats = citation_stats("A[1] B[2] C[1] D[9]", 3)
    assert stats["total"] == 4
    assert stats["unique"] == 3
    assert stats["valid"] == 3
    assert stats["bogus"] == 1


def test_无引用文本原样返回():
    assert validate_citations("普通回答,没有引用。", 5) == "普通回答,没有引用。"
