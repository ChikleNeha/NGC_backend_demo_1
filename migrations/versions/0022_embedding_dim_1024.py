"""Switch embedding columns to halfvec(1024) for the local multilingual embed model.

Revision ID: 0022
Revises: 0021
"""

from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | None = None
depends_on: str | None = None

KNOWLEDGE_INDEX = (
    "CREATE INDEX ix_knowledge_chunks_embedding_hnsw ON knowledge_chunks "
    "USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)"
)
COMPLAINTS_INDEX = (
    "CREATE INDEX ix_complaints_embedding_hnsw ON complaints "
    "USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)"
)


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_embedding_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_complaints_embedding_hnsw")
    op.execute("UPDATE knowledge_chunks SET embedding = NULL")
    op.execute("UPDATE complaints SET embedding = NULL")
    op.execute("DELETE FROM embedding_cache")
    op.execute("ALTER TABLE knowledge_chunks ALTER COLUMN embedding TYPE halfvec(1024)")
    op.execute("ALTER TABLE complaints ALTER COLUMN embedding TYPE halfvec(1024)")
    op.execute("ALTER TABLE embedding_cache ALTER COLUMN vector TYPE halfvec(1024)")
    op.execute(KNOWLEDGE_INDEX)
    op.execute(COMPLAINTS_INDEX)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_embedding_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_complaints_embedding_hnsw")
    op.execute("UPDATE knowledge_chunks SET embedding = NULL")
    op.execute("UPDATE complaints SET embedding = NULL")
    op.execute("DELETE FROM embedding_cache")
    op.execute("ALTER TABLE knowledge_chunks ALTER COLUMN embedding TYPE halfvec(2048)")
    op.execute("ALTER TABLE complaints ALTER COLUMN embedding TYPE halfvec(2048)")
    op.execute("ALTER TABLE embedding_cache ALTER COLUMN vector TYPE halfvec(2048)")
    op.execute(KNOWLEDGE_INDEX)
    op.execute(COMPLAINTS_INDEX)
