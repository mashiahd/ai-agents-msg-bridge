"""known addresses of an account that is already in use"""

from ipaddress import ip_address, ip_network

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def _group(address: str) -> str:
    """Return an address the way logins are remembered: IPv4, or an IPv6 /64."""
    try:
        parsed = ip_address(address)
    except ValueError:
        return "unknown"
    parsed = getattr(parsed, "ipv4_mapped", None) or parsed
    return str(ip_network((str(parsed), 64), strict=False)) if parsed.version == 6 else str(parsed)


def upgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT count(*) FROM admin_account")) == 0:
        return  # a new installation: its first login is the admin's own
    # "unknown" also says that this account is not new, when nobody is logged in right now
    seen = {"unknown": 0}
    for address, at in connection.execute(sa.text("SELECT address, last_seen_at FROM admin_sessions")):
        seen[_group(address)] = max(at, seen.get(_group(address), 0))
    for address, at in seen.items():
        connection.execute(
            sa.text("INSERT OR IGNORE INTO admin_addresses (address, last_login_at) VALUES (:address, :at)"),
            {"address": address, "at": at},
        )


def downgrade() -> None:
    pass  # the addresses stay: the version before reads the same table
