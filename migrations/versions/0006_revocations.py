"""revocations"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "revocations",
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("external_msg_id", sa.Text(), nullable=False),
        sa.Column("revoked_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("platform", "scope", "external_msg_id"),
    )
    # deletions that happened before this table existed: the messages themselves, and quotes of them
    for column, condition in (("external_msg_id", "is_deleted = 1"), ("reply_to_msg_id", "quoted_type = 'revoked'")):
        op.execute(
            "INSERT OR IGNORE INTO revocations (platform, scope, external_msg_id, revoked_at) "
            "SELECT c.platform, CASE c.chat_type WHEN 'private' THEN 'private' ELSE i.external_id END, "
            f"m.{column}, unixepoch() * 1000 FROM messages AS m JOIN chats AS c ON c.id = m.chat_id "
            f"JOIN chat_identities AS i ON i.chat_id = c.id WHERE m.{condition} AND m.{column} IS NOT NULL"
        )


def downgrade() -> None:
    op.drop_table("revocations")
