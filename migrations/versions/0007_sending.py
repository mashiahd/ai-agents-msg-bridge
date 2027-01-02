"""sending"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # both off: nobody may send until the admin says so, for the agent and for the chat
    op.add_column("ai_agents", sa.Column("max_sends_per_day", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("chats", sa.Column("allow_sending", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "sent_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("agent_id", sa.Integer(), nullable=False),
        sa.Column("chat_id", sa.Integer(), nullable=False),
        sa.Column("sent_at", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("provider_msg_id", sa.Text(), nullable=True),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["agent_id"], ["ai_agents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("agent_id", "request_id", name="uq_sent_messages_request"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_sent_messages_agent_time", "sent_messages", ["agent_id", "sent_at"])
    op.create_index("ix_sent_messages_chat", "sent_messages", ["chat_id"])


def downgrade() -> None:
    op.drop_table("sent_messages")
    op.drop_column("chats", "allow_sending")
    op.drop_column("ai_agents", "max_sends_per_day")
