"""each agent has its own limit of requests a minute"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ai_agents", sa.Column("max_requests_per_minute", sa.Integer(), nullable=False, server_default="60"))


def downgrade() -> None:
    op.drop_column("ai_agents", "max_requests_per_minute")
