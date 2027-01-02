"""chats contacts messages"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("chats",
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("platform", sa.Text(), nullable=False),
    sa.Column("chat_type", sa.Text(), nullable=False),
    sa.Column("state", sa.Text(), nullable=False),
    sa.Column("title", sa.Text(), nullable=True),
    sa.Column("alias", sa.Text(), nullable=True),
    sa.Column("category", sa.Text(), nullable=True),
    sa.Column("description", sa.Text(), server_default="", nullable=False),
    sa.Column("retention_days", sa.Integer(), server_default="3", nullable=False),
    sa.Column("last_sender_name", sa.Text(), nullable=True),
    sa.Column("last_seen_at", sa.Integer(), nullable=False),
    sa.Column("seen_count", sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("platform", "alias", name="uq_chats_platform_alias"),
    sqlite_autoincrement=True
    )
    with op.batch_alter_table("chats", schema=None) as batch_op:
        batch_op.create_index("ix_chats_platform_state_seen", ["platform", "state", "last_seen_at"], unique=False)

    op.create_table("contacts",
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("custom_name", sa.Text(), nullable=True),
    sa.Column("push_name", sa.Text(), nullable=True),
    sa.Column("aliases", sa.Text(), server_default="[]", nullable=False),
    sa.PrimaryKeyConstraint("id"),
    sqlite_autoincrement=True
    )
    op.create_table("chat_identities",
    sa.Column("platform", sa.Text(), nullable=False),
    sa.Column("external_id", sa.Text(), nullable=False),
    sa.Column("chat_id", sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("platform", "external_id")
    )
    with op.batch_alter_table("chat_identities", schema=None) as batch_op:
        batch_op.create_index("ix_chat_identities_chat", ["chat_id"], unique=False)

    op.create_table("contact_identities",
    sa.Column("platform", sa.Text(), nullable=False),
    sa.Column("identifier_type", sa.Text(), nullable=False),
    sa.Column("identifier_value", sa.Text(), nullable=False),
    sa.Column("contact_id", sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(["contact_id"], ["contacts.id"], ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("platform", "identifier_type", "identifier_value")
    )
    with op.batch_alter_table("contact_identities", schema=None) as batch_op:
        batch_op.create_index("ix_contact_identities_contact", ["contact_id"], unique=False)

    op.create_table("messages",
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("chat_id", sa.Integer(), nullable=False),
    sa.Column("external_msg_id", sa.Text(), nullable=False),
    sa.Column("contact_id", sa.Integer(), nullable=True),
    sa.Column("from_me", sa.Integer(), nullable=False),
    sa.Column("timestamp", sa.Integer(), nullable=False),
    sa.Column("msg_type", sa.Text(), nullable=False),
    sa.Column("text", sa.Text(), nullable=True),
    sa.Column("media_meta", sa.Text(), nullable=True),
    sa.Column("is_edited", sa.Integer(), server_default="0", nullable=False),
    sa.Column("edited_at", sa.Integer(), nullable=True),
    sa.Column("is_deleted", sa.Integer(), server_default="0", nullable=False),
    sa.Column("reply_to_msg_id", sa.Text(), nullable=True),
    sa.Column("quoted_type", sa.Text(), nullable=True),
    sa.Column("quoted_preview", sa.Text(), nullable=True),
    sa.Column("quoted_from_me", sa.Integer(), server_default="0", nullable=False),
    sa.Column("quoted_contact_id", sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
    sa.ForeignKeyConstraint(["contact_id"], ["contacts.id"], ondelete="SET NULL"),
    sa.ForeignKeyConstraint(["quoted_contact_id"], ["contacts.id"], ondelete="SET NULL"),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("chat_id", "external_msg_id", name="uq_messages_chat_external"),
    sqlite_autoincrement=True
    )
    with op.batch_alter_table("messages", schema=None) as batch_op:
        batch_op.create_index("ix_messages_chat_time", ["chat_id", "timestamp", "id"], unique=False)
        batch_op.create_index("ix_messages_contact", ["contact_id"], unique=False)
        batch_op.create_index("ix_messages_external", ["external_msg_id"], unique=False)
        batch_op.create_index("ix_messages_quoted_contact", ["quoted_contact_id"], unique=False)
        batch_op.create_index("ix_messages_reply", ["reply_to_msg_id", "chat_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("messages", schema=None) as batch_op:
        batch_op.drop_index("ix_messages_reply")
        batch_op.drop_index("ix_messages_quoted_contact")
        batch_op.drop_index("ix_messages_external")
        batch_op.drop_index("ix_messages_contact")
        batch_op.drop_index("ix_messages_chat_time")

    op.drop_table("messages")
    with op.batch_alter_table("contact_identities", schema=None) as batch_op:
        batch_op.drop_index("ix_contact_identities_contact")

    op.drop_table("contact_identities")
    with op.batch_alter_table("chat_identities", schema=None) as batch_op:
        batch_op.drop_index("ix_chat_identities_chat")

    op.drop_table("chat_identities")
    op.drop_table("contacts")
    with op.batch_alter_table("chats", schema=None) as batch_op:
        batch_op.drop_index("ix_chats_platform_state_seen")

    op.drop_table("chats")
