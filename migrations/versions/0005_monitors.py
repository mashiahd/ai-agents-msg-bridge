"""monitors"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "monitors",
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("last_event_at", sa.Integer(), nullable=True),
        sa.Column("announced", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("source"),
    )


def downgrade() -> None:
    op.drop_table("monitors")
