"""people seen in each approved group"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_members",
        sa.Column("chat_id", sa.Integer(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contact_id", sa.Integer(), sa.ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("first_seen_at", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", sa.Integer(), nullable=False),
        sa.Column("message_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("chat_id", "contact_id"),
    )
    op.create_index("ix_chat_members_contact", "chat_members", ["contact_id"])
    # whoever wrote the messages that are stored now
    op.execute(
        "INSERT INTO chat_members (chat_id, contact_id, first_seen_at, last_seen_at, message_count) "
        "SELECT m.chat_id, m.contact_id, min(m.timestamp), max(m.timestamp), count(*) FROM messages m "
        "JOIN chats c ON c.id = m.chat_id WHERE c.chat_type = 'group' AND c.state = 'approved' "
        "AND m.contact_id IS NOT NULL AND m.from_me = 0 GROUP BY m.chat_id, m.contact_id"
    )


def downgrade() -> None:
    op.drop_index("ix_chat_members_contact", "chat_members")
    op.drop_table("chat_members")
