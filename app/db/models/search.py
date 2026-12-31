"""Knowledge indexing, embeddings and category alias search tables (spec 11)."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)

DOCUMENT_STATES = (
    "uploaded",
    "parsing",
    "chunking",
    "embedding",
    "indexing",
    "indexed",
    "failed",
    "superseded",
    "deleted",
)
STATE_LIST = ",".join(f"'{state}'" for state in DOCUMENT_STATES)

# The language-aware full text expression is immutable because the configuration is
# chosen from a constant list, not from the dictionary registry at query time.
TSV_EXPR = (
    "to_tsvector(CASE WHEN language = 'en' THEN 'english'::regconfig"
    " ELSE 'simple'::regconfig END, coalesce({column}, ''))"
)


class HalfVector(UserDefinedType[str]):
    """pgvector halfvec(1024). Vectors are written with explicit SQL casts."""

    cache_ok = True

    def __init__(self, precision: int = 1024) -> None:
        super().__init__()
        self.precision = precision

    def get_col_spec(self, **kw: Any) -> str:
        return f"halfvec({self.precision})"


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        CheckConstraint("doc_type IN ('policy','sop','faq')", name="ck_knowledge_documents_type"),
        CheckConstraint("language IN ('en','mr','hi')", name="ck_knowledge_documents_language"),
        CheckConstraint("acl IN ('public','staff')", name="ck_knowledge_documents_acl"),
        CheckConstraint(f"state IN ({STATE_LIST})", name="ck_knowledge_documents_state"),
        Index("ix_knowledge_documents_key_state", "document_key", "state"),
        Index("ix_knowledge_documents_sha_state", "sha256", "state"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    document_key: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    doc_type: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(Text)
    acl: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, server_default=sql_text("1"))
    state: Mapped[str] = mapped_column(Text, server_default=sql_text("'uploaded'"))
    sha256: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    storage_key: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(Integer)
    parser_version: Mapped[str | None] = mapped_column(Text)
    chunker_version: Mapped[str | None] = mapped_column(Text)
    embedding_model: Mapped[str | None] = mapped_column(Text)
    embedding_dim: Mapped[int | None] = mapped_column(Integer)
    uploaded_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("staff_users.staff_id"), index=True
    )
    error_code: Mapped[str | None] = mapped_column(Text)
    superseded_by: Mapped[str | None] = mapped_column(Text, ForeignKey("knowledge_documents.id"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    indexed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        CheckConstraint("language IN ('en','mr','hi')", name="ck_knowledge_chunks_language"),
        CheckConstraint("acl IN ('public','staff')", name="ck_knowledge_chunks_acl"),
        UniqueConstraint("document_id", "position", name="uq_knowledge_chunks_document_position"),
        Index("ix_knowledge_chunks_active", "active"),
        Index(
            "ix_knowledge_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "halfvec_cosine_ops"},
            postgresql_with={"m": 16, "ef_construction": 64},
        ),
        Index("ix_knowledge_chunks_tsv_gin", "tsv", postgresql_using="gin"),
        Index(
            "ix_knowledge_chunks_text_trgm",
            "text",
            postgresql_using="gin",
            postgresql_ops={"text": "gin_trgm_ops"},
        ),
    )

    chunk_id: Mapped[str] = mapped_column(Text, primary_key=True)
    document_id: Mapped[str] = mapped_column(Text, ForeignKey("knowledge_documents.id"), index=True)
    document_version: Mapped[int] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer)
    heading_path: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    token_count: Mapped[int] = mapped_column(Integer)
    language: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(Text)
    embedding: Mapped[str | None] = mapped_column(HalfVector(), nullable=True)
    tsv: Mapped[Any] = mapped_column(
        TSVECTOR, Computed(TSV_EXPR.format(column="text"), persisted=True)
    )
    acl: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, server_default=sql_text("true"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class IndexState(Base):
    __tablename__ = "index_state"
    __table_args__ = (CheckConstraint("id = 1", name="ck_index_state_single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, server_default=sql_text("1"))
    index_version: Mapped[int] = mapped_column(BigInteger, server_default=sql_text("0"))
    embedding_model: Mapped[str | None] = mapped_column(Text)
    embedding_dim: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class IndexJob(Base):
    __tablename__ = "index_jobs"
    __table_args__ = (
        CheckConstraint("kind IN ('index','reindex')", name="ck_index_jobs_kind"),
        CheckConstraint(
            "state IN ('queued','running','done','failed')", name="ck_index_jobs_state"
        ),
        Index("ix_index_jobs_state", "state"),
    )

    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    document_id: Mapped[str] = mapped_column(Text, ForeignKey("knowledge_documents.id"), index=True)
    kind: Mapped[str] = mapped_column(Text, server_default=sql_text("'index'"))
    state: Mapped[str] = mapped_column(Text, server_default=sql_text("'queued'"))
    attempts: Mapped[int] = mapped_column(Integer, server_default=sql_text("0"))
    error_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class EmbeddingCache(Base):
    __tablename__ = "embedding_cache"

    content_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    model: Mapped[str] = mapped_column(Text, primary_key=True)
    dim: Mapped[int] = mapped_column(Integer, primary_key=True)
    vector: Mapped[str] = mapped_column(HalfVector())
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class CategoryAlias(Base):
    __tablename__ = "category_aliases"
    __table_args__ = (
        CheckConstraint("language IN ('en','mr','hi')", name="ck_category_aliases_language"),
        UniqueConstraint("category_id", "language", "alias", name="uq_category_aliases_term"),
        Index("ix_category_aliases_tsv_gin", "tsv", postgresql_using="gin"),
        Index(
            "ix_category_aliases_alias_trgm",
            "alias",
            postgresql_using="gin",
            postgresql_ops={"alias": "gin_trgm_ops"},
        ),
    )

    alias_id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    category_id: Mapped[str] = mapped_column(Text, ForeignKey("categories.category_id"), index=True)
    language: Mapped[str] = mapped_column(Text)
    alias: Mapped[str] = mapped_column(Text)
    tsv: Mapped[Any] = mapped_column(
        TSVECTOR, Computed(TSV_EXPR.format(column="alias"), persisted=True)
    )
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


EMBEDDING_DIM = 1024
