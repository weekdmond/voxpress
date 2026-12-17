"""Keep the original bytes and precise locations of each local text version."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "c8e7f6a5b432"
down_revision = "b7d6e5f4a321"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("videos", "articles"):
        op.alter_column(table, "published_at", nullable=True)
    op.create_index("idx_tasks_video_started", "tasks", ["video_id", "started_at", "id"])
    op.create_table(
        "local_sources",
        sa.Column(
            "video_id", sa.Text(), sa.ForeignKey("videos.id", ondelete="RESTRICT"), primary_key=True
        ),
        sa.Column("sha256", sa.Text(), nullable=False, unique=True),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("original", sa.LargeBinary(), nullable=False),
        sa.Column("parser_version", sa.Integer(), nullable=False),
        sa.Column("segments", JSONB(), nullable=False),
        sa.Column("segment_count", sa.Integer(), nullable=False),
        sa.Column("character_count", sa.Integer(), nullable=False),
        sa.Column("initial_stage", sa.Text(), nullable=False),
        sa.Column("authorized_by", UUID(as_uuid=True), nullable=False),
        sa.Column("authorization", sa.Text(), nullable=False),
        sa.Column(
            "imported_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("kind IN ('txt','srt','vtt')", name="ck_local_sources_kind"),
        sa.CheckConstraint(
            "initial_stage IN ('correct','organize')", name="ck_local_sources_stage"
        ),
    )
    op.create_table(
        "local_import_requests",
        sa.Column("request_id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "video_id",
            sa.Text(),
            sa.ForeignKey("local_sources.video_id", ondelete="CASCADE"),
            nullable=False,
        ),
    )


def downgrade():
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (SELECT FROM local_sources)
            OR EXISTS (SELECT FROM videos WHERE published_at IS NULL)
            OR EXISTS (SELECT FROM articles WHERE published_at IS NULL)
            OR EXISTS (SELECT FROM tasks WHERE source_url LIKE 'local://%')
    """)
    ):
        raise RuntimeError("Local imports or undated sources exist. Restore a pre-import backup.")
    op.drop_index("idx_tasks_video_started", table_name="tasks")
    op.drop_table("local_import_requests")
    op.drop_table("local_sources")
    for table in ("videos", "articles"):
        op.alter_column(table, "published_at", nullable=False)
