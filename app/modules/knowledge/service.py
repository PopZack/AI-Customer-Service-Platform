"""Knowledge 业务用例:知识库 CRUD + 文档上传 + 索引状态查询 + 检索预览。

文档上传只负责"落盘 + 建记录",真正的解析/切块/向量化交给后台任务
(app/tasks/document_tasks.py),接口立即返回、前端轮询状态。
"""
import hashlib
import logging
from pathlib import Path
from uuid import uuid4

from fastapi import UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.rag.cache import bump_version
from app.ai.rag.config import SUPPORTED_EXTENSIONS
from app.ai.rag.retriever import retrieve
from app.common.exceptions.handler import AppException
from app.config.settings import get_settings
from app.models.knowledge import Document, DocumentStatus, KnowledgeBase
from app.models.user_system import User
from app.modules.knowledge.repository.knowledge_repository import (
    DocumentChunkRepository,
    DocumentRepository,
    KnowledgeBaseRepository,
)
from app.modules.knowledge.schemas import (
    ChunkResponse,
    DocumentResponse,
    KnowledgeBaseCreateRequest,
    KnowledgeBaseResponse,
    SearchHit,
)

logger = logging.getLogger(__name__)


class KnowledgeService:
    """知识库业务服务。"""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.kb_repo = KnowledgeBaseRepository(session)
        self.doc_repo = DocumentRepository(session)
        self.chunk_repo = DocumentChunkRepository(session)

    # ── 知识库 ────────────────────────────────────────────

    async def create_kb(
        self, req: KnowledgeBaseCreateRequest, user_id: int | None
    ) -> KnowledgeBaseResponse:
        kb = await self.kb_repo.create(
            name=req.name,
            description=req.description,
            status=1,
            visibility=req.visibility,
            created_by=user_id,
        )
        await self.session.commit()
        return KnowledgeBaseResponse.model_validate(kb)

    async def list_kbs(self, user: User | None) -> list[KnowledgeBaseResponse]:
        """知识库列表,按可见性过滤:私有库只给创建者与客服看。"""
        from app.common.security.acl import can_read_kb

        kbs = await self.kb_repo.list_recent()
        visible = [kb for kb in kbs if await can_read_kb(self.session, user, kb.id)]
        return [KnowledgeBaseResponse.model_validate(k) for k in visible]

    async def get_kb(self, kb_id: int, user: User | None = None) -> KnowledgeBase:
        """取知识库(含可见性校验):无权限按不存在处理(404 不泄露存在性)。"""
        from app.common.security.acl import can_read_kb

        kb = await self.kb_repo.get_by_id(kb_id)
        if kb is None or not await can_read_kb(self.session, user, kb_id):
            raise AppException(404, "知识库不存在")
        return kb

    # ── 文档 ──────────────────────────────────────────────

    async def upload_document(
        self, kb_id: int, file: UploadFile, user: User | None
    ) -> tuple[DocumentResponse, bool]:
        """保存上传文件并创建文档记录(status=上传中),不在此处做解析。

        版本语义(Wave3),返回 (文档, 是否新建):
        1. 同 KB 同文件名 + 同内容 hash → **幂等**:返回既有当前版本,
           不重做索引(未变化的文档零成本,这是"增量"的本义)
        2. 同文件名 + 内容变了 → 旧版本置 is_current=False(块保留供
           追溯),新建文档走完整索引;检索层只查当前版本 ——
           旧政策不会继续进入模型上下文
        3. 新文件名 → 普通新建
        """
        await self.get_kb(kb_id, user)

        filename = file.filename or "unnamed"
        suffix = Path(filename).suffix.lower()
        if suffix not in SUPPORTED_EXTENSIONS:
            raise AppException(
                400,
                f"不支持的文件类型 {suffix},当前支持:{', '.join(sorted(SUPPORTED_EXTENSIONS))}",
            )

        settings = get_settings()
        raw = await file.read()
        max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
        if len(raw) > max_bytes:
            raise AppException(400, f"文件超过 {settings.MAX_UPLOAD_MB}MB 上限")
        if not raw:
            raise AppException(400, "上传的文件是空的")

        content_hash = hashlib.sha256(raw).hexdigest()

        # ── 版本判重:同 KB 同名当前版本 ──
        from sqlalchemy import select

        current = (
            (
                await self.session.execute(
                    select(Document)
                    .where(
                        Document.kb_id == kb_id,
                        Document.file_name == filename,
                        Document.is_current.is_(True),
                    )
                    .order_by(Document.id.desc())
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        if current is not None and current.content_hash == content_hash:
            # 内容未变:幂等返回。落盘的新文件删掉(旧版本的 storage_path 仍有效)
            return self._to_response(current), False

        # 内容变了(或旧数据无 hash):旧版本降级为历史版本
        if current is not None:
            current.is_current = False
            await self.session.commit()

        # 落盘文件名加随机前缀:避免同名覆盖,也避免用户文件名里的路径分隔符
        upload_dir = Path(settings.UPLOAD_DIR)
        upload_dir.mkdir(parents=True, exist_ok=True)
        stored_path = upload_dir / f"{uuid4().hex}_{Path(filename).name}"
        stored_path.write_bytes(raw)

        doc = await self.doc_repo.create(
            kb_id=kb_id,
            file_name=filename,
            file_size=len(raw),
            file_type=suffix.lstrip("."),
            storage_path=str(stored_path),
            status=DocumentStatus.UPLOADED,
            upload_user=user.id if user else None,
            content_hash=content_hash,
        )
        await self.session.commit()
        return self._to_response(doc), True

    async def list_documents(
        self, kb_id: int, user: User | None = None
    ) -> list[DocumentResponse]:
        await self.get_kb(kb_id, user)
        docs = await self.doc_repo.list_by_kb(kb_id)
        return [self._to_response(d) for d in docs]

    async def get_document(
        self, kb_id: int, document_id: int, user: User | None = None
    ) -> DocumentResponse:
        doc = await self._require_document(kb_id, document_id, user)
        return self._to_response(doc)

    async def list_chunks(
        self, kb_id: int, document_id: int, user: User | None = None
    ) -> list[ChunkResponse]:
        await self._require_document(kb_id, document_id, user)
        chunks = await self.chunk_repo.list_by_document(document_id)
        return [ChunkResponse.model_validate(c) for c in chunks]

    async def delete_document(
        self, kb_id: int, document_id: int, user: User | None = None
    ) -> None:
        """删除文档及其切块(向量随行删除),并清理落盘文件。"""
        doc = await self._require_document(kb_id, document_id, user)
        storage_path = doc.storage_path

        await self.chunk_repo.delete_by_document(document_id)
        await self.doc_repo.delete(doc)
        await self.session.commit()
        # 检索缓存即刻失效,防止删掉的文档在 TTL 内仍能搜到(测试抓出的问题)
        await bump_version()

        if storage_path:
            try:
                Path(storage_path).unlink(missing_ok=True)
            except OSError as e:
                # 文件删除失败不应让接口失败(DB 已清理)
                logger.warning("删除落盘文件失败 %s: %s", storage_path, e)

    # ── 检索预览 ──────────────────────────────────────────

    async def search(
        self, query: str, kb_id: int | None, top_k: int, user: User | None = None
    ) -> list[SearchHit]:
        """直接跑一遍混合检索,用于调参与演示(不经过 LLM)。

        不指定 kb_id 时按用户可见范围检索(ACL 同聊天链路);
        指定了 kb_id 则先校验该库可见性。
        """
        from app.common.security.acl import allowed_kb_ids, can_read_kb

        if kb_id is not None:
            if not await can_read_kb(self.session, user, kb_id):
                raise AppException(404, "知识库不存在")
            scope: list[int] | None = [kb_id]
        else:
            scope = await allowed_kb_ids(self.session, user)
        chunks = await retrieve(self.session, query, kb_ids=scope, top_k=top_k)
        return [
            SearchHit(
                chunk_id=c.chunk_id,
                document_id=c.document_id,
                file_name=c.file_name,
                content=c.content,
                rrf_score=c.rrf_score,
            )
            for c in chunks
        ]

    # ── 内部 ──────────────────────────────────────────────

    async def _require_document(
        self, kb_id: int, document_id: int, user: User | None = None
    ) -> Document:
        """取文档并校验:存在于该 KB + KB 对该用户可见(404 不泄露存在性)。"""
        await self.get_kb(kb_id, user)
        doc = await self.doc_repo.get_by_id(document_id)
        if doc is None or doc.kb_id != kb_id:
            raise AppException(404, "文档不存在")
        return doc

    @staticmethod
    def _to_response(doc: Document) -> DocumentResponse:
        resp = DocumentResponse.model_validate(doc)
        resp.status_text = DocumentStatus.TEXT.get(doc.status, "未知")
        return resp
