"""Table definitions. Structure changes go through a migration."""

from sqlalchemy import CheckConstraint, Column, ForeignKey, Index, Integer, MetaData, Table, Text, UniqueConstraint

metadata = MetaData()

secrets = Table(
    "secrets",
    metadata,
    Column("name", Text, primary_key=True, nullable=False),
    Column("ciphertext", Text, nullable=False),
    Column("last4", Text, nullable=False),
    Column("updated_at", Integer, nullable=False),
)

settings = Table(
    "settings",
    metadata,
    Column("name", Text, primary_key=True, nullable=False),
    Column("value", Text, nullable=False),
    Column("updated_at", Integer, nullable=False),
)

chats = Table(
    "chats",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("platform", Text, nullable=False),
    Column("chat_type", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("title", Text),
    Column("alias", Text),
    Column("category", Text),
    Column("description", Text, nullable=False, server_default=""),
    Column("retention_days", Integer, nullable=False, server_default="3"),
    Column("last_sender_name", Text),
    Column("last_seen_at", Integer, nullable=False),
    Column("seen_count", Integer, nullable=False),
    Column("allow_sending", Integer, nullable=False, server_default="0"),
    Column("custom_title", Text),  # of a group: what the admin calls it
    Column("community", Text),  # the name of the WhatsApp community a group belongs to
    Column("community_checked_at", Integer),  # epoch seconds, NULL: nobody was asked yet
    UniqueConstraint("platform", "alias", name="uq_chats_platform_alias"),
    Index("ix_chats_platform_state_seen", "platform", "state", "last_seen_at"),
    sqlite_autoincrement=True,
)

chat_identities = Table(
    "chat_identities",
    metadata,
    Column("platform", Text, primary_key=True, nullable=False),
    Column("external_id", Text, primary_key=True, nullable=False),
    Column("chat_id", ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
    Index("ix_chat_identities_chat", "chat_id"),
)

contacts = Table(
    "contacts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("custom_name", Text),
    Column("push_name", Text),
    Column("aliases", Text, nullable=False, server_default="[]"),
    sqlite_autoincrement=True,
)

contact_identities = Table(
    "contact_identities",
    metadata,
    Column("platform", Text, primary_key=True, nullable=False),
    Column("identifier_type", Text, primary_key=True, nullable=False),
    Column("identifier_value", Text, primary_key=True, nullable=False),
    Column("contact_id", ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False),
    Index("ix_contact_identities_contact", "contact_id"),
)

chat_members = Table(
    "chat_members",
    metadata,
    Column("chat_id", ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True, nullable=False),
    Column("contact_id", ForeignKey("contacts.id", ondelete="CASCADE"), primary_key=True, nullable=False),
    Column("first_seen_at", Integer, nullable=False),
    Column("last_seen_at", Integer, nullable=False),
    Column("message_count", Integer, nullable=False),
    Index("ix_chat_members_contact", "contact_id"),
)

messages = Table(
    "messages",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("chat_id", ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
    Column("external_msg_id", Text, nullable=False),
    Column("contact_id", ForeignKey("contacts.id", ondelete="SET NULL")),
    Column("from_me", Integer, nullable=False),
    Column("timestamp", Integer, nullable=False),
    Column("msg_type", Text, nullable=False),
    Column("text", Text),
    Column("media_meta", Text),
    Column("is_edited", Integer, nullable=False, server_default="0"),
    Column("edited_at", Integer),
    Column("is_deleted", Integer, nullable=False, server_default="0"),
    Column("reply_to_msg_id", Text),
    Column("quoted_type", Text),
    Column("quoted_preview", Text),
    Column("quoted_from_me", Integer, nullable=False, server_default="0"),
    Column("quoted_contact_id", ForeignKey("contacts.id", ondelete="SET NULL")),
    UniqueConstraint("chat_id", "external_msg_id", name="uq_messages_chat_external"),
    Index("ix_messages_chat_time", "chat_id", "timestamp", "id"),
    Index("ix_messages_external", "external_msg_id"),
    Index("ix_messages_reply", "reply_to_msg_id", "chat_id"),
    Index("ix_messages_contact", "contact_id"),
    Index("ix_messages_quoted_contact", "quoted_contact_id"),
    sqlite_autoincrement=True,
)

# chats that wait for a decision: their last message, for the admin only
waiting_messages = Table(
    "waiting_messages",
    metadata,
    Column("chat_id", ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True, nullable=False),
    Column("external_msg_id", Text, nullable=False),
    Column("timestamp", Integer, nullable=False),
    Column("from_me", Integer, nullable=False),
    Column("sender_name", Text),
    Column("msg_type", Text, nullable=False),
    Column("text", Text),
)

revocations = Table(
    "revocations",
    metadata,
    Column("platform", Text, primary_key=True, nullable=False),
    Column("scope", Text, primary_key=True, nullable=False),
    Column("external_msg_id", Text, primary_key=True, nullable=False),
    Column("revoked_at", Integer, nullable=False),
)

# chats the admin deleted. Only a hash: an id can be a phone number
forgotten_chats = Table(
    "forgotten_chats",
    metadata,
    Column("id_hash", Text, primary_key=True, nullable=False),
    Column("forgotten_at", Integer, nullable=False),
)

ai_agents = Table(
    "ai_agents",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", Text, nullable=False),
    Column("slug", Text, nullable=False),
    Column("is_active", Integer, nullable=False, server_default="1"),
    Column("key_hash", Text),
    Column("key_last4", Text),
    Column("key_cipher", Text),
    Column("key_changed_at", Integer, nullable=False),
    Column("user_agent_regex", Text),
    Column("allowed_platforms", Text, nullable=False, server_default="[]"),
    Column("allowed_categories", Text, nullable=False, server_default="[]"),
    Column("max_messages", Integer, nullable=False, server_default="400"),
    Column("max_sends_per_day", Integer, nullable=False, server_default="0"),
    Column("max_requests_per_minute", Integer, nullable=False, server_default="60"),
    UniqueConstraint("slug", name="uq_ai_agents_slug"),
    UniqueConstraint("key_hash", name="uq_ai_agents_key_hash"),
    sqlite_autoincrement=True,
)

agent_ips = Table(
    "agent_ips",
    metadata,
    Column("agent_id", ForeignKey("ai_agents.id", ondelete="CASCADE"), primary_key=True, nullable=False),
    Column("ip", Text, primary_key=True, nullable=False),
    Column("first_seen_at", Integer, nullable=False),
    Column("last_seen_at", Integer, nullable=False),
)

sent_messages = Table(
    "sent_messages",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("agent_id", ForeignKey("ai_agents.id", ondelete="CASCADE"), nullable=False),
    Column("chat_id", ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
    Column("sent_at", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("provider_msg_id", Text),
    Column("request_id", Text),
    UniqueConstraint("agent_id", "request_id", name="uq_sent_messages_request"),
    Index("ix_sent_messages_agent_time", "agent_id", "sent_at"),
    Index("ix_sent_messages_chat", "chat_id"),
    sqlite_autoincrement=True,
)

admin_account = Table(
    "admin_account",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("username", Text, nullable=False),
    Column("password_hash", Text, nullable=False),
    Column("password_changed_at", Integer, nullable=False),
    Column("otp_enabled_at", Integer),
    Column("otp_last_step", Integer),
    CheckConstraint("id = 1", name="ck_admin_account_one_row"),
)

admin_sessions = Table(
    "admin_sessions",
    metadata,
    Column("token_hash", Text, primary_key=True, nullable=False),
    Column("created_at", Integer, nullable=False),
    Column("last_seen_at", Integer, nullable=False),
    Column("address", Text, nullable=False),
    Column("user_agent", Text, nullable=False),
)

admin_addresses = Table(
    "admin_addresses",
    metadata,
    Column("address", Text, primary_key=True, nullable=False),
    Column("last_login_at", Integer, nullable=False),
)

monitors = Table(
    "monitors",
    metadata,
    Column("source", Text, primary_key=True, nullable=False),
    Column("last_event_at", Integer),
    Column("announced", Text),
)
