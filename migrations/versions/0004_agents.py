"""agents"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ai_agents",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Integer(), server_default="1", nullable=False),
        sa.Column("key_hash", sa.Text(), nullable=True),
        sa.Column("key_last4", sa.Text(), nullable=True),
        sa.Column("key_changed_at", sa.Integer(), nullable=False),
        sa.Column("user_agent_regex", sa.Text(), nullable=True),
        sa.Column("allowed_platforms", sa.Text(), server_default="[]", nullable=False),
        sa.Column("allowed_categories", sa.Text(), server_default="[]", nullable=False),
        sa.Column("max_messages", sa.Integer(), server_default="400", nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug", name="uq_ai_agents_slug"),
        sa.UniqueConstraint("key_hash", name="uq_ai_agents_key_hash"),
        sqlite_autoincrement=True,
    )
    op.create_table(
        "agent_ips",
        sa.Column("agent_id", sa.Integer(), nullable=False),
        sa.Column("ip", sa.Text(), nullable=False),
        sa.Column("first_seen_at", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["agent_id"], ["ai_agents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("agent_id", "ip"),
    )


def downgrade() -> None:
    op.drop_table("agent_ips")
    op.drop_table("ai_agents")
