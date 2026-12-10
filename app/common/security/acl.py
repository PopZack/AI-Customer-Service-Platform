"""KB 访问控制(Wave3):谁能检索到哪些知识库。

蓝图红线的落地位置:「权限过滤不能等到 LLM 生成之后才做;
未授权内容不能进入模型上下文」。所有检索入口(retriever 的
kb_ids 参数)都必须先过这里 —— 权限是检索的前置条件,不是
事后审计。

模型(单租户阶段的务实设计):
  - PUBLIC  KB:全员可检索(默认,存量数据与旧行为兼容)
  - PRIVATE KB:创建者 + agent 角色可检索
  - agent 角色:客服人员 —— 既是工单台的使用门槛,也是私有 KB
    的检索授权(客服需要看到客户看不到的内部资料才能干活)

判断开销:一次小查询(该用户的角色 code 集合)+ 一次 KB 列表。
刻意不做缓存:每轮对话一次的成本可忽略,缓存会让"权限变更生效"
出现延迟窗口 —— 权限语义优先于性能。
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import KBVisibility, KnowledgeBase
from app.models.user_system import Role, User, user_role

logger = logging.getLogger(__name__)

#: 客服角色编码(与迁移 d5e6f7a8b9c0 播种的角色对应)
AGENT_ROLE_CODE = "agent"


async def get_role_codes(session: AsyncSession, user: User | None) -> set[str]:
    """用户拥有的角色编码集合。未登录返回空集。"""
    if user is None:
        return set()
    rows = await session.execute(
        select(Role.code)
        .join(user_role, user_role.c.role_id == Role.id)
        .where(user_role.c.user_id == user.id)
    )
    return set(rows.scalars())  # select(单列) 返回 str,不是 ORM 对象


async def is_agent(session: AsyncSession, user: User | None) -> bool:
    """是否客服(工单台与私有 KB 检索的门槛)。"""
    return AGENT_ROLE_CODE in await get_role_codes(session, user)


async def allowed_kb_ids(session: AsyncSession, user: User | None) -> list[int] | None:
    """用户可检索的 KB ID 列表。None = 不限制(全库可见)。

    返回 None 的场景:库内只有 PUBLIC KB(或用户是 agent)——
    kb_ids=None 让检索走原有全库路径,零权限开销。
    有 PRIVATE KB 且用户非 agent 非创建者时,返回显式白名单。
    """
    rows = await session.execute(
        select(KnowledgeBase.id, KnowledgeBase.visibility, KnowledgeBase.created_by)
    )
    kbs = rows.all()

    if not any(kb.visibility == KBVisibility.PRIVATE for kb in kbs):
        return None  # 没有私有库,无需过滤

    if await is_agent(session, user):
        return None  # 客服全库可见

    user_id = user.id if user else None
    allowed = [
        kb.id
        for kb in kbs
        if kb.visibility == KBVisibility.PUBLIC or kb.created_by == user_id
    ]
    return allowed


async def can_read_kb(session: AsyncSession, user: User | None, kb_id: int) -> bool:
    """单个 KB 的读权限(列表/详情/文档管理入口用)。"""
    kb = await session.get(KnowledgeBase, kb_id)
    if kb is None:
        return False
    if kb.visibility == KBVisibility.PUBLIC:
        return True
    if user is not None and kb.created_by == user.id:
        return True
    return await is_agent(session, user)
