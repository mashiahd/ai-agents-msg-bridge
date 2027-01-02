"""agent keys, encrypted, so that the message for an agent can be shown again"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ai_agents", sa.Column("key_cipher", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("ai_agents", "key_cipher")
