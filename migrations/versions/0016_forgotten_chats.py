"""chats the admin deleted from the list, so that a restore does not bring their messages back"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "forgotten_chats",
        sa.Column("id_hash", sa.Text(), primary_key=True, nullable=False),
        sa.Column("forgotten_at", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("forgotten_chats")
