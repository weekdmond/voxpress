"""Record creator provenance without inventing legacy attribution."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "g2a4c6e8f0b1"
down_revision = "f1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tasks", sa.Column("requested_by_user_id", UUID(as_uuid=True), nullable=True))
    op.add_column("tasks", sa.Column("origin_request_id", UUID(as_uuid=True), nullable=True))
    op.add_column("creators", sa.Column("imported_by_user_id", UUID(as_uuid=True), nullable=True))
    op.add_column("creators", sa.Column("import_request_id", UUID(as_uuid=True), nullable=True))
    op.add_column(
        "creators",
        sa.Column("import_method", sa.Text(), nullable=False, server_default="legacy_unknown"),
    )
    op.alter_column("creators", "import_method", server_default="unknown")


def downgrade():
    op.drop_column("tasks", "origin_request_id")
    op.drop_column("tasks", "requested_by_user_id")
    op.drop_column("creators", "import_method")
    op.drop_column("creators", "import_request_id")
    op.drop_column("creators", "imported_by_user_id")
