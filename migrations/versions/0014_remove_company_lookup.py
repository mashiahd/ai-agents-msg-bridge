"""the company lookup is gone: remove its key and model"""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM secrets WHERE name = 'gemini_api_key'")
    op.execute("DELETE FROM settings WHERE name = 'gemini_model'")


def downgrade() -> None:
    """The key cannot come back. An older version asks for it again."""
