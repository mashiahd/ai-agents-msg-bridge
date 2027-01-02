"""the last message of each chat that waits for a decision"""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "waiting_messages",
        sa.Column("chat_id", sa.Integer(), sa.ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True, nullable=False),
        sa.Column("external_msg_id", sa.Text(), nullable=False),
        sa.Column("timestamp", sa.Integer(), nullable=False),
        sa.Column("from_me", sa.Integer(), nullable=False),
        sa.Column("sender_name", sa.Text(), nullable=True),
        sa.Column("msg_type", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("waiting_messages")
