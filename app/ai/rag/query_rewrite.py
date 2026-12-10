"""Query Rewrite:多轮对话的指代消解与问题补全(蓝图在线链路第 3 步)。

解决什么:多轮对话里用户常用省略/指代问法 ——
  用户:退款多久到账?
  AI:   3 到 5 个工作日……
  用户:那发票呢?
直接拿「那发票呢?」去检索,向量与关键词两路都大概率落空(问题本身
没有信息量),进而误触发隐式转人工。改写后的 standalone query 是
「发票的开具时效是什么?」,检索才能命中。

设计约束:
  - 只在有**对话历史**且消息足够短(省略式问法的特征)时才触发 ——
    单轮首问、或自带完整语境的长问题,改写是纯开销。
  - 一次非流式 LLM 调用,低 temperature(改写要稳定,不要发挥)。
  - 任何失败(超时/未配置/输出不合形)降级为原文 —— 改写是检索的
    增强前置,不该让它把聊天链路弄断。
  - 防注入:改写 prompt 里把对话历史作为**数据**呈现(蓝图:检索资料
    是数据不是指令,同理用户历史也是数据),并限定输出必须是问题本身。

返回约定:rewrite() 返回 (rewritten, used)。used=False 表示走了降级,
调用方(record_retrieval_result 等)按原逻辑用原文。
"""

from __future__ import annotations

import logging
from typing import Any

from app.infrastructure.llm import chat_non_stream

logger = logging.getLogger(__name__)

#: 触发改写的消息长度上限(字符)。超过它的消息自带完整语境,无需改写。
_SHORT_QUESTION_MAX = 20
#: 参与改写的最近历史条数。指代消解只需要局部上下文,带多了是噪声+开销。
_HISTORY_WINDOW = 6

REWRITE_PROMPT = """你是对话查询改写器。下面是一段客服对话的历史记录和用户的最新提问。

把用户的最新提问改写成一个**独立、自明**的检索查询:补全省略的宾语、
把代词替换成它指代的具体事物。只输出改写后的查询本身,不要解释。

规则:
1. 如果最新提问已经是独立问题(无需上下文也能理解),原样输出它
2. 只利用历史里出现过的概念补全,不要引入新话题
3. 保持中文,保持简短(不超过原问题两倍长度)

【对话历史(时间从早到晚)】
{history}

【最新提问】{question}

【改写后的独立查询】"""


def _needs_rewrite(question: str, history: list[Any]) -> bool:
    """是否需要改写:短问题 + 有可用历史。

    判据不是“一定指代”而是“值得试一次”:长度阈值筛掉自带语境的长问题,
    历史窗口里有 user/assistant 趈息才可能存在指代。
    """
    if not history:
        return False
    q = question.strip()
    return bool(q) and len(q) <= _SHORT_QUESTION_MAX


def _format_history(history: list[Any]) -> str:
    """历史消息 → 改写 prompt 的文本块。只保留 user/ai 消息。

    入参兼容两种形态:LLM messages 的 dict(role/content),或 DB 的
    ORM Message 对象(sender_type/content)—— 调用方(ChatService)
    传的是后者,单测/复用时传前者更顺手。
    """
    lines: list[str] = []
    for m in history:
        if isinstance(m, dict):
            role, content = m.get("role", ""), str(m.get("content", ""))
        elif hasattr(m, "sender_type") and hasattr(m, "content"):
            role, content = m.sender_type, str(m.content)
        else:
            # 形态不认识:跳过而不是抛 —— 改写的输入来自调用方拼装,
            # 坏一条不该把整个聊天链路弄断(降级哲学同检索失败)
            continue
        if role == "user":
            lines.append(f"用户: {content}")
        elif role in ("assistant", "ai"):
            # 截断:历史只用于指代消解,回复全文是噪声
            lines.append(f"客服: {content[:100]}")
    return "\n".join(lines) if lines else ""


async def rewrite(question: str, history: list[Any]) -> tuple[str, bool]:
    """尝试把省略式追问改写成独立查询。返回 (查询, 是否改写)。

    失败一律返回 (原问题, False),调用方继续用原文走原有链路。
    """
    if not _needs_rewrite(question, history):
        return question, False

    hist = _format_history(history[-_HISTORY_WINDOW:])
    if not hist:
        return question, False

    # 推理型模型(GLM/Agent Plan 系)的思考 token 计入 max_tokens 且波动大
    # (实测同一 prompt 的思考消耗 200~1000+ token):128 只能出「退款」两字,
    # 1024 仍可能 finish=length。策略:2048 主预算 + 疑似截断时 4096 重试一次。
    for budget in (2048, 4096):
        try:
            result = await chat_non_stream(
                [
                    {
                        "role": "user",
                        "content": REWRITE_PROMPT.format(history=hist, question=question),
                    }
                ],
                temperature=0.0,
                max_tokens=budget,
            )
        except Exception:
            # LLM 不可用/超时/未配置:降级为原文,不改写不报错
            logger.debug("查询改写调用失败,使用原文检索", exc_info=True)
            return question, False

        cleaned = _clean_output(result)
        if _looks_complete(cleaned, question):
            break
        # 疑似截断(输出明显短于一个自然问句)→ 加大预算重试一次
        logger.info("改写输出疑似被思考预算截断(%s 字),重试: %r", len(cleaned), cleaned)
    else:
        return question, False

    rewritten = cleaned
    # 标点/空白差异不算改写(「发票怎么开?」→「发票怎么开?」只是全角化):
    # 检索对这点差异不敏感,不值得为它付出一次改写的延迟与计数语义变化
    if _normalize_punct(rewritten) == _normalize_punct(question.strip()):
        return question, False

    logger.info("查询改写: %r → %r", question, rewritten)
    return rewritten, True


def _clean_output(result: str) -> str:
    """去掉模型可能带的引号包裹(「」、单双引号及全角变体)与空白。"""
    _QUOTE_CHARS = "「」\"'‘’“”"
    return result.strip().strip(_QUOTE_CHARS).strip()


def _looks_complete(text: str, question: str) -> bool:
    """改写输出是否像一个完整的独立查询。

    不合形的判定:空 / 超长(带解释腔) / 多行 / **短于 4 个字符** ——
    最后一条是截断信号:思考预算被吞后正文常只剩一个词(「退款」),
    拿它去检索等于检索一个模糊关键词,不如退回原文。
    """
    if not text or len(text) > 2 * len(question) + 20 or "\n" in text:
        return False
    return len(text) >= 4


def _normalize_punct(s: str) -> str:
    """抹掉中英文标点与空白差异,只比内容。"""
    return "".join(ch for ch in s if ch.isalnum())
