"""wave2: parent-child two-level chunking (document_chunk.parent_id)

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-10

变更内容:
1. document_chunk 增加 parent_id 自引用列(可空)
   - child 块(检索单元)指向同文档内的 parent 块(小节级上下文单元)
   - NULL = 父块自身,或 Wave2 之前的旧数据(行为兼容:检索不会对
     旧数据做 parent 展开,等文档重建索引后自然升级)
2. parent_id 索引:parent 展开(上下文组装)按 parent_id 批量取块

设计取舍:旧数据**不回填**。两级结构只有走新索引链路才完整,
迁移脚本对存量文档无脑回填需要重切块(切块逻辑变过,块边界不一致),
等于把「重建索引」藏进迁移 —— 违背本项目「迁移是显式动作」的约定。
存量文档想要父子结构,删掉重传即可。
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3d4e5f6a7b8"
down_revision: str | Sequence[str] | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE document_chunk "
        "ADD COLUMN IF NOT EXISTS parent_id bigint "
        "REFERENCES document_chunk(id) ON DELETE CASCADE"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_document_chunk_parent "
        "ON document_chunk (parent_id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_document_chunk_parent")
    op.execute("ALTER TABLE document_chunk DROP COLUMN IF EXISTS parent_id")
