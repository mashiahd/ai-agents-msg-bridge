"""groups: the community they belong to, and the admin's own name for them"""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("custom_title", sa.Text(), nullable=True))
    op.add_column("chats", sa.Column("community", sa.Text(), nullable=True))
    op.add_column("chats", sa.Column("community_checked_at", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("chats", "community_checked_at")
    op.drop_column("chats", "community")
    op.drop_column("chats", "custom_title")
