"""wave3: KB visibility column + seed roles (customer/agent)

Revision ID: d5e6f7a8b9c0
Revises: c3d4e5f6a7b8
Create Date: 2026-12-10

变更内容:
1. knowledge_base 增加 visibility 列(0 公开 / 1 私有,默认 0)
   - 检索层按此过滤:私有 KB 仅创建者与客服可检索,
     未授权内容不进入模型上下文(蓝图红线)
2. 播种角色:customer(注册默认)/ agent(客服,可检索私有 KB、
   可访问工单台)
   - 幂等:ON CONFLICT DO NOTHING,重复执行安全

设计取舍:
- 不建 KB ACL 明细表:单租户阶段 visibility + owner(created_by)
  覆盖了"谁能检索到什么"的核心问题;完整 RBAC(permission 表
  已有结构)留给多租户阶段
- 存量 KB 默认 PUBLIC:旧行为完全不变,权限收紧是显式动作
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d5e6f7a8b9c0"
down_revision: str | Sequence[str] | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: 角色编码与语义(应用层 app/models/user_system.py 的 Role 对应)
_ROLES = [
    ("customer", "客户", "普通用户:注册默认角色,只能检索公开知识库"),
    ("agent", "客服", "可检索私有知识库、访问工单台(指派/回复/关单)"),
]


def upgrade() -> None:
    op.execute(
        "ALTER TABLE knowledge_base "
        "ADD COLUMN IF NOT EXISTS visibility smallint NOT NULL DEFAULT 0"
    )
    for code, name, description in _ROLES:
        op.execute(
            f"INSERT INTO role (name, code, description) "
            f"VALUES ('{name}', '{code}', '{description}') "
            f"ON CONFLICT (code) DO NOTHING"
        )


def downgrade() -> None:
    # 角色不删:user_role 可能已引用;删列即可回滚权限过滤行为
    op.execute("ALTER TABLE knowledge_base DROP COLUMN IF EXISTS visibility")
