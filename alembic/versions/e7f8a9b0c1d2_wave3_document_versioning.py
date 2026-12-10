"""wave3: document versioning (content_hash, is_current)

Revision ID: e7f8a9b0c1d2
Revises: d5e6f7a8b9c0
Create Date: 2026-12-10

变更内容:
1. document 增加 content_hash(SHA-256,上传时计算)
   - 同 KB 同文件名 + 同内容 hash 的重复上传 → 幂等返回旧文档,
     不重做索引("增量":未变化的文档零成本)
2. document 增加 is_current(默认 true)
   - 同名新版本上传后,旧版本置 false:块保留供追溯,检索层
     只查当前版本 —— 旧政策不再进入模型上下文(蓝图
     「Document Version:避免使用旧政策」)
3. (kb_id, file_name, is_current) 复合索引:版本判重查询走索引

存量数据:is_current 默认 true,行为不变;content_hash 为 NULL,
判重逻辑把 NULL 视为"无法判重,走版本升级",不误伤旧数据。
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7f8a9b0c1d2"
down_revision: str | Sequence[str] | None = "d5e6f7a8b9c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE document ADD COLUMN IF NOT EXISTS content_hash varchar(64)"
    )
    op.execute(
        "ALTER TABLE document ADD COLUMN IF NOT EXISTS is_current boolean "
        "NOT NULL DEFAULT true"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_document_kb_name_current "
        "ON document (kb_id, file_name, is_current)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_document_kb_name_current")
    op.execute("ALTER TABLE document DROP COLUMN IF EXISTS is_current")
    op.execute("ALTER TABLE document DROP COLUMN IF EXISTS content_hash")
