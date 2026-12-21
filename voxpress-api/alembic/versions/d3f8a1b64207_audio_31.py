"""Keep ASR vocabulary, provider checkpoints, and the original timeline per tenant."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "d3f8a1b64207"
down_revision = "c8e7f6a5b432"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("creators", sa.Column("asr_terms", JSONB(), nullable=False, server_default="[]"))
    op.add_column("tasks", sa.Column("asr_job", JSONB()))
    op.add_column("task_stage_runs", sa.Column("asr_provider_id", sa.Text()))
    op.add_column("transcripts", sa.Column("asr_timeline", JSONB()))
    for table in ("tasks", "task_stage_runs"):
        op.alter_column(table, "cost_cny", type_=sa.Numeric(17, 9))


def downgrade():
    for table in ("tasks", "task_stage_runs"):
        op.alter_column(table, "cost_cny", type_=sa.Numeric(12, 4))
    op.drop_column("transcripts", "asr_timeline")
    op.drop_column("task_stage_runs", "asr_provider_id")
    op.drop_column("tasks", "asr_job")
    op.drop_column("creators", "asr_terms")
