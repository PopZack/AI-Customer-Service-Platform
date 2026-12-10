"""Citation 后端验证(蓝图在线链路第 12 步 Answer Validation 的一部分)。

红线(蓝图原文):「Citation 应由检索系统提供真实来源 ID,模型只负责
关联,后端验证引用是否存在、是否属于本次检索」。

现状的问题:prompt 要求模型输出 [n] 标注,但 [n] 对应的编号只在拼上下文
时存在,没有任何后端校验 —— 模型编一个 [7](上下文只有 3 条资料)也
畅通无阻,用户看到的引用是假的,faithfulness 评测也被骗过。

本模块做的事:
  validate_citations(answer, cited_total) → ValidationResult
  - 提取回答里的 [n] 标注
  - 校验 1 ≤ n ≤ cited_total(引用了不存在的资料条目 = 编造)
  - 校验引用不重复冗余(同一编号标 N 次是模型啰嗦,不致命,只报告)
  - 剥除非法标注:把 [n>total] 的引用改写为无标注文本 —— 不能让假引用
    留在给用户看的回答里,但也不能因此打断回答(引用是增强不是前提)

刻意不做:验证引用编号是否"支持对应陈述"(那需要 NLI 语义判断,
属于 LLM 裁判的职责,评测层已有 faithfulness)。这里只做确定性的
结构性校验 —— 编号存在性,零成本零误判。
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

#: 匹配 [n] 引用标注(1~3 位数字;全角[1]也认,中文模型常输出全角)
_CITATION_RE = re.compile(r"[\[【](\d{1,3})[\]】]")


def extract_citations(text: str) -> list[int]:
    """提取文本中全部引用编号(保持出现顺序,含重复)。"""
    return [int(m) for m in _CITATION_RE.findall(text)]


def validate_citations(answer: str, cited_total: int) -> str:
    """校验并修正回答中的引用标注,返回净化后的回答。

    Args:
        answer: 模型的回答原文
        cited_total: 本次拼进上下文的资料条数(合法引用编号上限)

    规则:
    - 合法引用(1 ≤ n ≤ cited_total):保留
    - 超界引用(n > cited_total 或 n < 1):剥除标注(替换为空串)。
      出现超界引用说明模型在编造编号 —— 记 warning,便于排查
      (频繁出现通常意味着上下文太长,模型忘了有几条资料)。
    - cited_total == 0(无资料回答)时,任何 [n] 都是编造,全部剥除。

    只改文本,不抛异常:引用是答案的增强,校验失败也不该影响回答交付。
    """

    def _sub(m: re.Match) -> str:
        n = int(m.group(1))
        if 1 <= n <= cited_total:
            return m.group(0)
        return ""

    cleaned = _CITATION_RE.sub(_sub, answer)
    if cleaned != answer:
        bogus = [n for n in extract_citations(answer) if not (1 <= n <= cited_total)]
        logger.warning("剥除超界引用标注 %s(本次仅 %s 条资料)", bogus, cited_total)
    return cleaned


def citation_stats(answer: str, cited_total: int) -> dict:
    """回答的引用统计(调试/监控/评测用,不改文本)。"""
    nums = extract_citations(answer)
    return {
        "total": len(nums),
        "unique": len(set(nums)),
        "valid": sum(1 for n in nums if 1 <= n <= cited_total),
        "bogus": sum(1 for n in nums if not (1 <= n <= cited_total)),
    }
