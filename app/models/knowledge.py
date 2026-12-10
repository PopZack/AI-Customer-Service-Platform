"""知识库系统模型: knowledge_base / document / document_chunk / vector_index。"""
from datetime import datetime
from typing import ClassVar

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.ai.rag.config import EMBEDDING_DIM
from app.infrastructure.database.base import Base, BigIntPKMixin


def _created_at() -> Mapped[datetime]:
    """统一的 created_at 列定义(仅创建时间,无 updated_at)。"""
    return mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        comment="创建时间",
    )


class DocumentStatus:
    """文档处理状态(与 Document.status 列取值一一对应)。

    流程:UPLOADED → PARSING → CHUNKING → EMBEDDING → INDEXED
    任一步骤异常 → FAILED,并把原因写入 Document.error_reason。
    """

    UPLOADED = 0
    PARSING = 1
    CHUNKING = 2
    EMBEDDING = 3
    INDEXED = 4
    FAILED = 5

    TEXT: ClassVar[dict[int, str]] = {
        0: "上传中",
        1: "解析中",
        2: "切块中",
        3: "向量化中",
        4: "已完成",
        5: "失败",
    }


class KBVisibility:
    """知识库可见性(Wave3 权限过滤)。

    - PUBLIC:全员可见可检索(默认 —— 存量数据与旧行为兼容)
    - PRIVATE:仅创建者与客服(agent 角色)可检索。
      检索层按此过滤:未授权 KB 的内容**不进入模型上下文**
      (蓝图红线:权限过滤不能等到 LLM 生成之后)。
    """

    PUBLIC = 0
    PRIVATE = 1

    TEXT: ClassVar[dict[int, str]] = {0: "公开", 1: "私有"}


# ── 知识库 ──────────────────────────────────────────────
class KnowledgeBase(Base, BigIntPKMixin):
    """知识库。"""

    __tablename__ = "knowledge_base"

    tenant_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("tenant.id", ondelete="SET NULL"), nullable=True, comment="所属租户"
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="知识库名称")
    description: Mapped[str | None] = mapped_column(Text, nullable=True, comment="描述")
    embedding_model: Mapped[str | None] = mapped_column(String(100), nullable=True, comment="嵌入模型")
    status: Mapped[int] = mapped_column(SmallInteger, default=1, nullable=False, comment="状态")
    #: 可见性:0 公开(默认) 1 私有(仅创建者与客服)—— 检索层按此过滤
    visibility: Mapped[int] = mapped_column(
        SmallInteger,
        default=KBVisibility.PUBLIC,
        nullable=False,
        comment="可见性:0公开 1私有(检索层过滤)",
    )
    created_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL"), nullable=True, comment="创建人"
    )
    created_at: Mapped[datetime] = _created_at()

    # 关联
    documents: Mapped[list["Document"]] = relationship(back_populates="knowledge_base", cascade="all, delete-orphan")


# ── 文档 ────────────────────────────────────────────────
class Document(Base, BigIntPKMixin):
    """文档。

    Wave3 版本语义:同 KB 同文件名的重复上传 = 新版本。
    - content_hash:文件内容 SHA-256,上传时算好 —— 内容没变则
      幂等(直接返回旧文档,不重做索引);"增量"指未变化的文档零成本。
    - is_current:当前生效版本;旧版本置 False(块保留供追溯,
      检索层只查 is_current 的文档 —— 旧政策不再进入上下文,
      这正是蓝图「Document Version:避免使用旧政策」的落地)。
    """

    __tablename__ = "document"

    kb_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("knowledge_base.id", ondelete="CASCADE"), nullable=False, comment="所属知识库"
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False, comment="文件名")
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="文件大小(字节)")
    file_type: Mapped[str | None] = mapped_column(String(50), nullable=True, comment="文件类型")
    storage_path: Mapped[str | None] = mapped_column(String(500), nullable=True, comment="存储路径")
    status: Mapped[int] = mapped_column(SmallInteger, default=0, nullable=False, comment="状态:0上传中 1解析中 2切块中 3向量化 4完成 5失败")
    error_reason: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="处理失败原因(status=5 时填写)"
    )
    #: 文件内容 SHA-256(上传时计算):同内容幂等,不重复索引
    content_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="内容 SHA-256(版本判重)"
    )
    #: 是否当前版本(False = 已被新版本替代,块保留供追溯但不再被检索)
    is_current: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否当前版本"
    )
    upload_user: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL"), nullable=True, comment="上传人"
    )
    created_at: Mapped[datetime] = _created_at()

    # 关联
    knowledge_base: Mapped["KnowledgeBase"] = relationship(back_populates="documents")
    chunks: Mapped[list["DocumentChunk"]] = relationship(back_populates="document", cascade="all, delete-orphan")


# ── 文档切块 ────────────────────────────────────────────
class DocumentChunk(Base, BigIntPKMixin):
    """文档切块(RAG 核心表)。

    Wave2 起为两级结构:child(检索单元,本表主体)+ parent(上下文单元,
    同文档内 parent_id 自引用的小节级块)。检索命中 child,上下文组装时
    展开 parent —— 检索粒度与上下文粒度解耦。
    parent_id IS NULL 的块视为「无父子结构的旧数据/父块自身」,行为兼容。
    """

    __tablename__ = "document_chunk"

    document_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("document.id", ondelete="CASCADE"), nullable=False, comment="所属文档"
    )
    chunk_no: Mapped[int] = mapped_column(Integer, nullable=False, comment="块序号")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="块内容")
    #: 本块所属父块(小节级上下文块)的 ID;父块自身与旧数据为 NULL
    parent_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("document_chunk.id", ondelete="CASCADE"),
        nullable=True,
        comment="父块 ID(两级切块;NULL=父块或旧数据)",
    )
    token_count: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="token 数")
    # pgvector 向量列。维度与 EMBEDDING_MODEL_NAME 绑定(见 app/ai/rag/config.py),
    # 换模型必须重建全量向量。bge 系列用余弦距离(<=>)检索。
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIM), nullable=True, comment="嵌入向量(512 维,pgvector)"
    )
    embedding_status: Mapped[int] = mapped_column(SmallInteger, default=0, nullable=False, comment="向量化状态:0未向量化 1已向量化 2失败")
    created_at: Mapped[datetime] = _created_at()

    # 关联
    document: Mapped["Document"] = relationship(back_populates="chunks")
    vector_index: Mapped["VectorIndex | None"] = relationship(back_populates="chunk", uselist=False, cascade="all, delete-orphan")
    # 子块(one-to-many:remote_side 指向本表的 FK 列 parent_id)
    children: Mapped[list["DocumentChunk"]] = relationship(
        back_populates="parent_chunk",
        remote_side="DocumentChunk.parent_id",
        cascade="all, delete-orphan",
    )
    # 父块(many-to-one;不加 cascade —— 删父块走数据库 FK 的 CASCADE)
    parent_chunk: Mapped["DocumentChunk | None"] = relationship(
        back_populates="children", remote_side="DocumentChunk.id"
    )


# ── 向量索引映射 ────────────────────────────────────────
class VectorIndex(Base, BigIntPKMixin):
    """向量索引映射(PG 记录 chunk 与向量库中 vector_id 的对应关系)。"""

    __tablename__ = "vector_index"

    chunk_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("document_chunk.id", ondelete="CASCADE"), nullable=False, unique=True, comment="所属切块"
    )
    vector_id: Mapped[str] = mapped_column(String(100), nullable=False, comment="向量库中的ID")
    platform: Mapped[str] = mapped_column(String(50), nullable=False, comment="向量平台:milvus/pgvector/es")
    created_at: Mapped[datetime] = _created_at()

    # 关联
    chunk: Mapped["DocumentChunk"] = relationship(back_populates="vector_index")
