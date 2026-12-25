"""Persist a safe failure category on tenant tasks."""

import sqlalchemy as sa
from alembic import op

revision = "e471cf264b38"
down_revision = "d3f8a1b64207"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tasks", sa.Column("failure_code", sa.Text()))


def downgrade():
    op.drop_column("tasks", "failure_code")
