"""Knowledge documents, chunks, embeddings and complaint search columns (spec 11).

Revision ID: 0021
Revises: 0020
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.models.search import HalfVector

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | None = None
depends_on: str | None = None

STATES = (
    "'uploaded','parsing','chunking','embedding','indexing','indexed',"
    "'failed','superseded','deleted'"
)
TSV_TEXT = (
    "to_tsvector(CASE WHEN language = 'en' THEN 'english'::regconfig"
    " ELSE 'simple'::regconfig END, coalesce(text, ''))"
)
TSV_ALIAS = (
    "to_tsvector(CASE WHEN language = 'en' THEN 'english'::regconfig"
    " ELSE 'simple'::regconfig END, coalesce(alias, ''))"
)
COMPLAINT_TSV = (
    "to_tsvector(CASE WHEN language = 'en' THEN 'english'::regconfig"
    " ELSE 'simple'::regconfig END, coalesce(text_masked, ''))"
)


def upgrade() -> None:
    op.create_table(
        "knowledge_documents",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("document_key", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("doc_type", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("acl", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("state", sa.Text(), nullable=False, server_default=sa.text("'uploaded'")),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("parser_version", sa.Text(), nullable=True),
        sa.Column("chunker_version", sa.Text(), nullable=True),
        sa.Column("embedding_model", sa.Text(), nullable=True),
        sa.Column("embedding_dim", sa.Integer(), nullable=True),
        sa.Column(
            "uploaded_by",
            sa.Text(),
            sa.ForeignKey("staff_users.staff_id"),
            nullable=True,
        ),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column(
            "superseded_by",
            sa.Text(),
            sa.ForeignKey("knowledge_documents.id"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("doc_type IN ('policy','sop','faq')"),
        sa.CheckConstraint("language IN ('en','mr','hi')"),
        sa.CheckConstraint("acl IN ('public','staff')"),
        sa.CheckConstraint(f"state IN ({STATES})"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_knowledge_documents_key_state",
        "knowledge_documents",
        ["document_key", "state"],
    )
    op.create_index(
        "ix_knowledge_documents_sha_state",
        "knowledge_documents",
        ["sha256", "state"],
    )
    op.create_index(
        "ix_knowledge_documents_uploaded_by",
        "knowledge_documents",
        ["uploaded_by"],
    )

    op.create_table(
        "knowledge_chunks",
        sa.Column("chunk_id", sa.Text(), nullable=False),
        sa.Column(
            "document_id",
            sa.Text(),
            sa.ForeignKey("knowledge_documents.id"),
            nullable=False,
        ),
        sa.Column("document_version", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("heading_path", sa.Text(), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("embedding", HalfVector(), nullable=True),
        sa.Column("tsv", postgresql.TSVECTOR(), sa.Computed(TSV_TEXT, persisted=True)),
        sa.Column("acl", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("language IN ('en','mr','hi')"),
        sa.CheckConstraint("acl IN ('public','staff')"),
        sa.UniqueConstraint(
            "document_id", "position", name="uq_knowledge_chunks_document_position"
        ),
        sa.PrimaryKeyConstraint("chunk_id"),
    )
    op.create_index("ix_knowledge_chunks_active", "knowledge_chunks", ["active"])
    op.create_index(
        "ix_knowledge_chunks_document_id",
        "knowledge_chunks",
        ["document_id"],
    )
    op.execute(
        "CREATE INDEX ix_knowledge_chunks_embedding_hnsw ON knowledge_chunks "
        "USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)"
    )
    op.execute("CREATE INDEX ix_knowledge_chunks_tsv_gin ON knowledge_chunks USING gin (tsv)")
    op.execute(
        "CREATE INDEX ix_knowledge_chunks_text_trgm ON knowledge_chunks "
        "USING gin (text gin_trgm_ops)"
    )

    op.create_table(
        "index_state",
        sa.Column("id", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("index_version", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("embedding_model", sa.Text(), nullable=True),
        sa.Column("embedding_dim", sa.Integer(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("id = 1"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.execute("INSERT INTO index_state (id) VALUES (1)")

    op.create_table(
        "index_jobs",
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column(
            "document_id",
            sa.Text(),
            sa.ForeignKey("knowledge_documents.id"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text(), nullable=False, server_default=sa.text("'index'")),
        sa.Column("state", sa.Text(), nullable=False, server_default=sa.text("'queued'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('index','reindex')"),
        sa.CheckConstraint("state IN ('queued','running','done','failed')"),
        sa.PrimaryKeyConstraint("job_id"),
    )
    op.create_index("ix_index_jobs_state", "index_jobs", ["state"])
    op.create_index("ix_index_jobs_document_id", "index_jobs", ["document_id"])

    op.create_table(
        "embedding_cache",
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("dim", sa.Integer(), nullable=False),
        sa.Column("vector", HalfVector(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("content_hash", "model", "dim"),
    )

    op.create_table(
        "category_aliases",
        sa.Column("alias_id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column(
            "category_id",
            sa.Text(),
            sa.ForeignKey("categories.category_id"),
            nullable=False,
        ),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("alias", sa.Text(), nullable=False),
        sa.Column("tsv", postgresql.TSVECTOR(), sa.Computed(TSV_ALIAS, persisted=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("language IN ('en','mr','hi')"),
        sa.UniqueConstraint("category_id", "language", "alias", name="uq_category_aliases_term"),
        sa.PrimaryKeyConstraint("alias_id"),
    )
    op.create_index("ix_category_aliases_category_id", "category_aliases", ["category_id"])
    op.execute("CREATE INDEX ix_category_aliases_tsv_gin ON category_aliases USING gin (tsv)")
    op.execute(
        "CREATE INDEX ix_category_aliases_alias_trgm ON category_aliases "
        "USING gin (alias gin_trgm_ops)"
    )
    # Backfill current English category names as aliases. Other languages are added by admins.
    op.execute(
        "INSERT INTO category_aliases (category_id, language, alias) "
        "SELECT category_id, 'en', category FROM categories"
    )
    op.execute(
        "INSERT INTO category_aliases (category_id, language, alias) "
        "SELECT category_id, 'en', subcategory FROM categories "
        "WHERE subcategory IS NOT NULL AND subcategory <> category"
    )

    op.add_column("complaints", sa.Column("embedding", HalfVector(), nullable=True))
    op.add_column("complaints", sa.Column("embedding_hash", sa.Text(), nullable=True))
    op.add_column("complaints", sa.Column("embedding_model", sa.Text(), nullable=True))
    op.add_column(
        "complaints",
        sa.Column(
            "tsv",
            postgresql.TSVECTOR(),
            sa.Computed(COMPLAINT_TSV, persisted=True),
        ),
    )
    op.execute(
        "CREATE INDEX ix_complaints_embedding_hnsw ON complaints "
        "USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)"
    )
    op.execute("CREATE INDEX ix_complaints_tsv_gin ON complaints USING gin (tsv)")
    op.execute(
        "CREATE INDEX ix_complaints_text_masked_trgm ON complaints "
        "USING gin (text_masked gin_trgm_ops)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_complaints_text_masked_trgm")
    op.execute("DROP INDEX IF EXISTS ix_complaints_tsv_gin")
    op.execute("DROP INDEX IF EXISTS ix_complaints_embedding_hnsw")
    op.drop_column("complaints", "tsv")
    op.drop_column("complaints", "embedding_model")
    op.drop_column("complaints", "embedding_hash")
    op.drop_column("complaints", "embedding")

    op.execute("DROP INDEX IF EXISTS ix_category_aliases_alias_trgm")
    op.execute("DROP INDEX IF EXISTS ix_category_aliases_tsv_gin")
    op.drop_index("ix_category_aliases_category_id", table_name="category_aliases")
    op.drop_table("category_aliases")

    op.drop_table("embedding_cache")

    op.drop_index("ix_index_jobs_document_id", table_name="index_jobs")
    op.drop_index("ix_index_jobs_state", table_name="index_jobs")
    op.drop_table("index_jobs")
    op.drop_table("index_state")

    op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_text_trgm")
    op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_tsv_gin")
    op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_embedding_hnsw")
    op.drop_index("ix_knowledge_chunks_document_id", table_name="knowledge_chunks")
    op.drop_index("ix_knowledge_chunks_active", table_name="knowledge_chunks")
    op.drop_table("knowledge_chunks")
    op.drop_index("ix_knowledge_documents_uploaded_by", table_name="knowledge_documents")
    op.drop_index("ix_knowledge_documents_sha_state", table_name="knowledge_documents")
    op.drop_index("ix_knowledge_documents_key_state", table_name="knowledge_documents")
    op.drop_table("knowledge_documents")
