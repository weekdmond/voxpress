"""Preserve stage attempts and distinguish unpriced usage from free work."""

from alembic import op
import sqlalchemy as sa

revision = "b7d6e5f4a321"
down_revision = "g2a4c6e8f0b1"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("tasks", "task_stage_runs"):
        op.add_column(
            table,
            sa.Column("cost_pending", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    op.add_column(
        "task_stage_runs", sa.Column("attempt", sa.Integer(), nullable=False, server_default="1")
    )
    op.drop_constraint("uq_task_stage_runs_task_stage", "task_stage_runs", type_="unique")
    op.create_unique_constraint(
        "uq_task_stage_runs_attempt", "task_stage_runs", ["task_id", "stage", "attempt"]
    )
    # Old counters covered the whole pipeline. Only a recorded current stage or
    # a running claim counts toward the new stage budget.
    op.execute("""
        UPDATE tasks t SET attempt_count = CASE WHEN status = 'running' OR EXISTS (
            SELECT FROM task_stage_runs r WHERE r.task_id = t.id AND r.stage = t.stage
        ) THEN 1 ELSE 0 END
        WHERE t.status IN ('queued', 'running')
    """)
    op.execute("""
        UPDATE task_stage_runs SET cost_pending = true
        WHERE provider = 'dashscope' AND (
            (cost_cny = 0 AND (total_tokens > 0 OR stage = 'transcribe'))
            OR (stage = 'transcribe' AND detail LIKE 'YouTube 字幕转写完成%')
        )
    """)
    op.execute("""
        UPDATE tasks SET cost_pending = true
        WHERE id IN (SELECT task_id FROM task_stage_runs WHERE cost_pending)
    """)


def downgrade():
    # Avoid silently destroying usage history on a downgrade.
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (SELECT FROM task_stage_runs GROUP BY task_id, stage HAVING count(*) > 1)
    """)
    ):
        raise RuntimeError(
            "Cannot downgrade with multiple stage attempts. Restore a pre-upgrade backup."
        )
    op.drop_constraint("uq_task_stage_runs_attempt", "task_stage_runs", type_="unique")
    op.create_unique_constraint(
        "uq_task_stage_runs_task_stage", "task_stage_runs", ["task_id", "stage"]
    )
    op.drop_column("task_stage_runs", "attempt")
    for table in ("tasks", "task_stage_runs"):
        op.drop_column(table, "cost_pending")
