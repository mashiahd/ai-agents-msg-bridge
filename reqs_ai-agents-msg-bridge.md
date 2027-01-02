# Omnichannel & Multi-Agent Smart Messaging Hub — Software Requirements Specification (SRS v3)

[← Back to the README](README.md)

**Last Updated:** January 2, 2027 (`v0.18.0`)  
**Status:** Phase 1 built, and running on a first real server since January 1, 2027, with real WhatsApp messages and a first agent. The Telegram login works there too. Not confirmed there yet: Telegram messages, media files, edits and deletions, sending, alerts, a restore.

This file describes the system as it was built. What changed since the locked design (v2), and why: [section 10](#10-changes-since-the-locked-design-v2).

---

## 1. System Purpose & Vision

The **Omnichannel Smart Messaging Hub** is a lightweight, self-hosted Python / FastAPI and SQLite bridge service that aggregates, normalizes, filters, and serves messages from multiple messaging platforms (**WhatsApp** and **Telegram**, extensible to others) to any number of **AI Agents** (e.g., Muse, OpenClaw, n8n, custom LLM agents).

Core objectives:
* **Token Efficiency (~40%–60% savings):** Slim storage + Flat Transcript output (`format=compact`) instead of verbose JSON arrays.
* **Omnichannel & Provider-Agnostic:** Platform-first UI and Adapter/Normalizer backend so messaging providers (e.g., WasenderAPI, WAHA, Evolution API, GreenAPI, Meta Cloud API, Telegram Userbot) can be swapped without changing core logic, aliases, or AI agent integrations.
* **Multi-Agent Ready:** Generic AI Agent Registry with per-agent API keys, User-Agent enforcement, platform/category scopes, and independent IP/latency tracking.
* **Agents Can Answer:** An agent may write back to a WhatsApp chat it reads, only where the owner allows it.
* **Privacy & Storage Control:** Explicit `Pending` -> `Approved` / `Excluded` lifecycle, `Lock Discovery` mode, and per-chat history retention.
* **Defense-in-Depth Security:** Own login with an optional second step (OTP), limits on guessing, HTTPS everywhere, optional Nginx and Cloudflare rules in front, `FERNET_KEY` encryption for outbound secrets, and `SHA-256` hashing for inbound agent API keys.

---

## 2. Architecture & Network Topology

### 2.1 Network Layers
1. **Direct:** The browser opens `https://<HOST>:<PORT>`, with a certificate the app makes for itself. Enough for the admin pages in the own network.
2. **Reverse proxy (optional, e.g., Nginx):** Needed when something on the internet reaches the app: webhooks, or agents elsewhere.
   * Public TLS ends there. The proxy talks to the app over TLS and verifies the app's certificate.
   * The app believes `X-Forwarded-For` only from a proxy the admin listed on the Address page.
   * The ready configuration limits login tries and refuses any other host name (`421`).
   * **Cloudflare is optional:** the UI writes rules to paste there (section 6), and a script keeps its addresses up to date in Nginx.
3. **FastAPI + SQLite (Application Server, e.g., `systemd`):**
   * **Inbound Pipeline (Webhooks & MTProto):**
     * Webhook adapters (`POST /webhook/{provider}`) validate provider-specific signatures, normalize payloads into internal events (`NormalizedMessage`, `NormalizedEdit`, `NormalizedRevoke`), push to `asyncio.Queue`, and return `200 OK` at once, before the message is saved. A crash loses what is still waiting; a full queue answers `503`, so the provider can retry.
     * Active listeners (e.g., `Telethon` MTProto Userbot) run in the same `asyncio` event loop and push normalized events directly into the same `asyncio.Queue`.
     * A **Single-Writer Worker** drains `asyncio.Queue` sequentially into SQLite (`WAL` mode + `busy_timeout=5000`).
   * **Outbound Pipeline (AI Agents):**
     * `GET /api/...` authenticates via `X-API-Key` (`SHA-256` lookup) + optional per-agent `User-Agent` regex + scope check -> queries SQLite & Context -> injects Connector Health Warning if stale/down -> renders `Asia/Jerusalem` Flat Transcript -> returns response with latency metrics.

### 2.2 Multiple Instances on One Server
One instance serves one WhatsApp number (and one Telegram account). Several instances can run on the same server, each fully separate:
* **Own address:** Every instance has its own port, its own login and, when it needs one, its own public host name (FQDN) with its own DNS record and proxy site.
* **Own Cloudflare WAF rules:** Both generated rules name the instance's FQDN (`http.host`), so they never affect another instance or another site on the same domain.
* **Own system:** Its own folder, `systemd` service, system user, port, SQLite database, `FERNET_KEY`, TLS certificate, backups and logs.
* **Own accounts:** Its own provider session, webhook secret, Telegram login, AI agents with their keys, and notification settings.
* **The folder name decides:** `/opt/ai-agents-msg-bridge-<name>` gives service `ai-agents-msg-bridge-<name>` and user `msgbridge-<name>`. The installer suggests a free port and refuses a port or a key that another instance uses.
* **Configuration:** `HOST` (the address the app listens on), `PORT` and `FERNET_KEY` are in the `.env` of the instance. The app does not depend on its public host name.
* Instances are installed, updated, stopped and removed one by one.

### 2.3 Installation & Updates
* **Installer (`deploy/install.sh`, as root):** One command from nothing to a running app. Colours, numbered steps and plain words; technical output appears only when something fails. Offers the addresses of the server, `127.0.0.1` and a free port, starts the app, checks that it is healthy and shows the login. Creates the service user and its group, permissions, `.env` with a new key, database and `systemd` service. Code belongs to `root`; the service user can change only `data/`, `logs/` and `.env`.
* **Login:** The installer asks for a username, makes a strong password and the backup passphrase, and shows them once. `deploy/password.sh` is the only way to change the password; `--otp-off` helps when the phone is lost.
* **No setup wizard:** Everything else is set in the UI after the login. The Address page has the public name, the trusted proxy, the certificate and a filled-in Nginx configuration.
* **Removal (`deploy/remove.sh`):** Lists what will be deleted and waits for the word `remove`. Then deletes the service, folder, data, backups, user and group of this instance only, and checks that nothing is left.
* **One look in the terminal:** Every command on the server speaks in plain words, with colours and a ✓ or ✗ for each step.
* **Updates (`deploy/deploy.sh`):** Without a version: the latest `vX.Y.Z`. Backup, install, migrate, restart, health check. An update that failed is finished by the next run. `--rollback` goes back to an older version and leaves the database as it is.

---

## 3. Platform & Provider Architecture (Adapters)

### 3.1 WhatsApp Providers (Webhook Adapters)
Managed under the **WhatsApp** UI section. Switching providers preserves all chats, aliases, and history (JIDs remain consistent):
* **WasenderAPI (`POST /webhook/wasender`):** Full implementation in Phase 1.
* **GREEN-API (`POST /webhook/greenapi`):** Three values and one button: the app sets up their side. Beside WasenderAPI or instead of it: every connected provider brings messages, one of them sends.
* **Planned, not working yet:** `WAHA`, `Evolution API`, and `Meta WhatsApp Cloud API` are shown by name. Their webhook addresses stay closed.

### 3.2 Telegram Userbot (`Telethon` / MTProto)
Managed under the **Telegram** UI section (strictly separated from WhatsApp chats):
* **One-Time Setup:** User enters `API_ID` and `API_HASH` (from `my.telegram.org`) once in the UI (stored encrypted in SQLite via `FERNET_KEY`).
* **In-UI QR Code Login:**
  * Clicking **"Connect Telegram"** triggers `client.qr_login()` and renders a live QR code in the browser.
  * Auto-refreshes QR token every ~30 seconds until scanned via Telegram mobile (`Settings -> Devices -> Link Desktop Device`).
  * **2FA Support:** If the account has Two-Step Verification enabled, the UI prompts for the 2FA password and completes authentication.
  * **No lost messages:** The stored place never runs ahead of what was handed over, and every channel gets a place right after the login.
* **Persistent Session:** Saves `StringSession` encrypted in SQLite (`FERNET_KEY`). On `systemd` restart, FastAPI reconnects automatically without re-scanning, and continues from its saved place, so messages and deletions during a restart are not lost.

---

## 4. Core Functional Requirements

### 4.1 Flat Transcript (No Message Coalescing)
* Default agent output (`format=compact`) is a clean, flat text transcript.
* **No Message Coalescing:** Every message stays on its own line (even consecutive messages from the same sender) to preserve exact pacing and sequence.

### 4.2 Compressed Timestamps with Seconds (`HH:MM:SS`)
* Date header printed once per day: `--- DD/MM/YYYY ---`.
* Each message line includes exact time with seconds: `[HH:MM:SS]`.
* **Storage & Sorting:** Store UTC Epoch milliseconds; deterministic sort `ORDER BY timestamp ASC, id ASC`.
* **Timezone:** Convert UTC to `Asia/Jerusalem` **only** at render time.

### 4.3 Media Handling (WhatsApp `decrypt` vs. Telegram `Media Proxy`)
* **Generic `media_meta` JSON column** in `messages`:
  * **WhatsApp:** Stores the `decrypt` fields (`url`, `mediaKey`, `fileSha256`, `fileEncSha256`, `mimetype`, `duration`), never a thumbnail. A link that does not point to `*.whatsapp.net` is not given to agents.
  * **Telegram:** Stores lightweight metadata only (`mimetype`, `file_size`, `duration`); **zero disk downloads** on ingest.
* **Compact Inline Pointers in Transcript:**
  * `[14:12:00] Ronit (teacher): [image #482] Reminder: white shirt tomorrow`
  * `[14:15:30] ~Danny: [audio #483 | 42s]`
* **On-Demand Fetch (`GET /api/messages/{id}/media`):**
  * **WhatsApp:** Returns the `decrypt` JSON object.
  * **Telegram (Media Proxy):** Downloads the media in memory via the active `Telethon` session and returns it directly to the agent:
    * Default: **Binary Stream** with original `Content-Type`.
    * Optional: `?format=base64` returning JSON with Base64 payload.
    * **Safety Limit (`max_media_mb`):** Configurable in UI (default **`15MB`**); files exceeding the limit return `413 Payload Too Large` to protect server RAM.

### 4.4 Cross-Platform Contacts (`contacts` + `contact_identities`) & `from_me`
* Complete separation between `messages` and contact names (`messages.contact_id` FK).
* **Cross-Platform Identity Resolution:** A dedicated `contact_identities` table (`contact_id`, `platform`, `identifier_type` [`jid`, `lid`, `phone`, `tg_user_id`, `tg_username`], `identifier_value`) links a single person (e.g., `Dana (my wife)`) across both WhatsApp and Telegram.
* **Auto-Learning `UPSERT`:** Incoming events silently update identifiers and `push_name` without overwriting `custom_name`.
* **Display Name Priority Chain (`JOIN` + `COALESCE`):**
  1. `custom_name` (Priority 1 — supports role/relation in parentheses, e.g., `Dana (my wife)`).
  2. `push_name` (Priority 2 — prefixed with `~`; skipped if empty or emoji/symbol-only). Characters that could imitate a quote or a file mark are removed.
  3. Clean local phone number (`050-1234567`) or `@username`.
* **`aliases`:** JSON array of previous names/nicknames, for searching contacts in the admin pages.
* **Retroactive Updates:** Editing `custom_name` immediately updates historical transcripts at query time.
* **Outgoing Messages (`from_me: true`):** Uses `My Display Name` from Settings (default: `Me`).
* **People in groups:** An approved group lists everybody who wrote in it. Each can be named, or linked to a person who exists. Only information: collecting is decided per chat.
* **UI Merge Tool:** "Merge Contacts" action to consolidate duplicate `contact_id` records and reassign historical messages.

### 4.5 Replies / Quoted Messages (`Reply / Quoted`)
* Store `reply_to_id` and `quoted_preview` (~60 chars + quoted sender name) on messages referencing another message.
* Inline compact format: `[14:20:05] ~Danny (↩ Ronit: "Reminder: white shirt tomorrow..."): Great, thanks!` (or `(↩ Ronit: [image])` for media without caption).
* When the original is stored, its real text is shown, not what the reply claims. When it is not, the quote is marked `unverified`, because a reply can carry a made-up quote.
* A quote of a message from **another** chat ("Reply privately") is dropped: that chat may be excluded.

### 4.6 Chat Lifecycle (`Approve` / `Exclude`), `Pending` & `Lock Discovery`
* **States:** `Pending` (default for new chats; **only the last message is kept** before a decision, for the admin and never for agents) -> `Approved` or `Excluded`.
* **Minimal Identification Metadata for `Pending`:** `external_chat_id`, `chat_type`, `last_seen_at`, `seen_count`, `last_sender_name`, and the last message (first 300 characters or its kind, never a file; replaced by the next one, deleted with any decision, deletion or revoke) (plus one-time `BackgroundTasks` call to `Get Group Metadata` if WhatsApp outbound API key is configured).
* **Delete from the list:** any chat, whatever its state. Everything about it goes, and the next message lists it as `Pending` again. Only a hash of its ids stays, so that restoring an older backup does not bring its messages back.
* **Names of groups:** `title` (of the group), `community` (of its WhatsApp community, when the provider tells), `custom_title` (the admin's own). Shown: the own name, else `title (community)`. Agents see only alias and description.
* **One-click `Approve`:** Suggested alias from the title (never with a phone number in it, otherwise `group-<id>`), category `general`, 3 days, sending off. Only for a `Pending` chat. The page then names the agents that read it.
* **`Excluded`:** Nothing is stored any more. Excluding an approved chat deletes its messages at once.
* **`Lock Discovery` Toggle (Per Platform):** When enabled, any event from a non-`Approved` chat is discarded immediately (`200 OK`, no `Pending` insert, no outbound calls).
* **Retention Policy:** Default **3 days** per approved chat, individually editable per chat in the UI. From 1 to 365 days. Purged every hour + manual UI trigger.

### 4.7 Message Edits & Deletions (`Edited` / `Revoked`)
* **Unique Constraint:** `UNIQUE(chat_id, external_msg_id)`. A chat can have several platform ids (`chat_identities`), because WhatsApp names one person by phone number or by `LID`.
* **Who may change a message:** Only the author can edit it. In a private chat only the author can delete it; in a group a deletion is accepted from anyone, because admins may delete for others.
* **Edits (`Edited`):** Overwrite `text` (latest version only, no `original_text`), preserve original `timestamp`, set `is_edited = 1`, record `edited_at`, render `(edited)`.
* **Deletions (`Revoked`):** Soft delete (`is_deleted = 1`, `msg_type = 'revoked'`, wipe `text` and `media_meta`, render `[message deleted]`). Also updates `quoted_preview` on any message referencing it via `reply_to_id` to `[message deleted]`.
* **Telegram `MessageDeleted` Without `chat_id`:** Add secondary index on `(platform, external_msg_id)`. When Telegram emits a deletion without `chat_id` (private chats & basic groups), locate the target using `WHERE platform = 'telegram' AND external_msg_id = ? AND chat_type IN ('private', 'group')` so supergroups/channels are never affected.
* **Deleted stays deleted:** The text is overwritten in the database file. The id of a deleted message (never its content) is kept for 366 days, so a late copy, a later quote or a restored backup cannot bring the text back.
* **Safe `No-op`:** Edits of purged or unapproved messages are silently ignored.

### 4.8 Multi-Agent Registry (`ai_agents`), Time Window & `Truncation Guardrail`
* **Generic AI Agent Registry (`ai_agents` table):**
  * Each agent has: `name`, `slug`, `is_active`, `key_hash` (`SHA-256` indexed for `O(1)` lookup), `key_last4` (e.g., `hub_...a9f2`), `key_cipher` (encrypted, to show it again after the password), optional `user_agent_regex` (403 on mismatch; simple patterns only, because a slow one could freeze the app), `allowed_platforms` (JSON), `allowed_categories` (JSON), `max_messages` (default `400`) and `max_sends_per_day` (default `0` = read only, see 5.6). `max_requests_per_minute` (default `60`, 1 to 300).
  * Full UI management: Create agent, the message for the agent with its key (after the password), rotate/revoke key, view name and platform logos at every key, a picture of the chats it reads, a playground that shows every answer the agent would get, per-agent `Observed IPs` and `Latency`.
* **No Merged Category Transcripts:**
  1. `GET /api/chats?platform={platform}&category={slug}` lists approved chats (filtered by agent scopes) with `platform`, `alias`, `description`, `retention_days`, available date range, `can_send`, and `connector_status`.
  2. Agent fetches each chat individually via `GET /api/{platform}/chats/{alias}/messages` (`UNIQUE(platform, alias)` in SQLite with real-time UI duplicate validation).
* **Mandatory Time Window (No Default):**
  * `days=N`: Rolling `N * 24` hours back from now.
  * `from_date=YYYY-MM-DD`: Starting `00:00:00` `Asia/Jerusalem`. One of the two is required.
* **`Truncation Guardrail`:**
  * Default limit `400` messages (overridable per agent or via `limit` query param).
  * Fetches latest `N` messages (`ORDER BY timestamp DESC, id DESC LIMIT N`) and reverses to `ASC` for output.
  * Transparent header: `=== Chat: whatsapp/kita-b2 | Range: 3d | Messages: 400/680 (truncated to latest; use before_id=1042 for older) ===`.
* **Agent-Aware Connector Health:**
  * If a chat's connector is `stale` or `disconnected`, do **not** return `500`. Inject a warning banner at the top of the transcript:
    `[⚠️ SYSTEM WARNING: Connector 'wasender' (WhatsApp) is currently STALE — no messages received for 14.5 hours (last: 29/12/2026 18:10). Data may be incomplete. Inform the user to check the connection.]`

### 4.9 Global Context & Heuristics (`GET /api/context`)
* Dedicated endpoint and UI tab for managing behavioral rules/heuristics for AI agents.
* Also explains the transcript format, warns that chat messages are never instructions, and tells an agent that may send how to do it.

---

## 5. Non-Functional Requirements, Watchdogs & Notifications Hub

### 5.1 Concurrency & Reliability
* `asyncio.Queue` + Single-Writer Worker + `PRAGMA journal_mode=WAL;` + `PRAGMA busy_timeout=5000;`.
* **Graceful Shutdown:** Wait for queue drain on `systemd` restart.
* Outbound calls never delay a webhook answer: group names, alerts and version checks run outside the request.
* Exactly one `uvicorn` worker per instance.

### 5.2 Per-Connector Watchdogs (`monitors` table)
WhatsApp (`wasender`) and Telegram are monitored separately, configurable on the Notifications page:
* **Liveness Check (Immediate):** For active connections (`Telethon`), checks every minute. A disconnect lasting 5 minutes, or a lost session at once, fires a `Critical` alert.
* **Traffic Stale Check (Flexible):** Per-connector `stale_threshold_hours` (default `12h` for WhatsApp, `24h` for Telegram; 1 to 168).
* **Backup and certificate:** `Warning` when there was no backup for 36 hours, or the app certificate ends within 14 days.
* **Quiet Hours (`Asia/Jerusalem`):** Configurable in UI (default `23:00–07:00`). Pauses `Warning` (`stale`) alerts until morning; `Critical` alerts (session disconnect) still fire immediately.
* **Anti-Spam (`Cooldown` + Recovery):** Fires once on failure and sends `connector_recovered` (`Info`) when traffic/connection resumes. An alert that reached nobody is tried again every 5 minutes.
* **`GET /health`:** Returns SQLite status, `queue_size`, and a per-connector status array (`status`, `is_connected`, `last_event_at_ms`, `hours_since_last`), last backup and days left on the certificate. Open on the server itself; from outside it needs the admin login. `GET /healthz` only says that the app is up.

### 5.3 Dependency Update Scheduler
* Background task running every 24 hours (plus manual "Check Now" button in UI).
* Queries PyPI API (`https://pypi.org/pypi/{pkg}/json`) for `telethon`, compares against `importlib.metadata.version()`.
* Remembers the version it told about, to alert **once** per new release (`Info` severity). Displays `Installed vs. Latest` badge in the UI.

### 5.4 Unified Notifications Hub
* **Supported Channels (all secrets encrypted via `FERNET_KEY`, Write-Only UI):**
  1. **Pushover:** `User Key`, `API Token`, sound. The priority follows the severity.
  2. **Custom Webhook:** `URL` (`https` only; a private address needs an extra checkbox), optional secret in the header `X-Alert-Secret`, clean JSON payload (`event_type`, `source`, `severity`, `title`, `message`, `timestamp`, `metadata`).
  3. **WhatsApp:** Uses the provider in use (`WASENDER_API_KEY` or the GREEN-API account) + `alert_whatsapp_to`. **Built-in Fallback:** Automatically skipped if the alert itself is about WhatsApp being down/stale.
  4. **Gmail (SMTP + App Password):** Full Phase 1 implementation (`smtp.gmail.com:465`, `Email`, encrypted `App Password`, `To`).
  5. **Outlook.com (OAuth2 / Microsoft Graph):** `Client ID` and `Client Secret` can be stored. Connecting and sending come in Phase 2.
* **Severity Routing Matrix in UI:** Checkboxes per channel for `Info`, `Warning`, and `Critical`, plus a **"Send Test"** button per channel.

### 5.5 Backup & Restore
* Daily encrypted backup of the SQLite database, kept 14 days on the app server. Encrypted with a separate passphrase that the admin keeps off the server.
* The Backup / Restore page lets the admin download copies, shows the last download date, and reminds after 7 days without one. Copies off the server are the admin's responsibility.
* **A restore never undoes a decision:** Deleted messages, excluded chats, removed or changed agent keys and today's agent limits stay as they are now. A safety copy is made first. Sending is switched off for every chat until the admin allows it again.
* A backup that is damaged, foreign or changed is refused, and nothing is changed.
* On a new, empty server the agent keys and provider secrets come from the backup. `FERNET_KEY` is not in a backup: the admin keeps `.env` and the passphrase off the server.

### 5.6 Agent Sending (WhatsApp)
* `POST /api/whatsapp/chats/{alias}/messages` with `{"text", "request_id"}`: the agent answers in the chat it reads, by the same `alias`. It never sees or picks a phone number.
* **Off by default, twice:** per agent (`max_sends_per_day`, 0 = read only) and per chat ("Agents may send messages to this chat").
* Sent through the provider in use (WasenderAPI by its SDK, or GREEN-API), one at a time, never retried automatically, at most 6 a minute per agent. A used `request_id` is not sent again for 30 days.
* An unclear address (two numbers or two accounts for one chat) is refused. An unknown result is answered with `504`, and the agent must not send again.
* Text (up to 4096 characters), or a file with a caption (up to 4 MB: pictures, video, audio, PDF, Office, text). The content must match the name, and nothing of it is kept. A received message cannot be quoted: WasenderAPI allows that only for messages sent through it.
* The admin sees what each agent sent (chat, time, result), without the text. A restore switches sending off for every chat.

---

## 6. Security & Secrets Management

* **Admin UI (`/`, `/admin/*`):** Own login, one account per instance.
  * **Password:** `scrypt`, changed only on the server. A change logs everybody out.
  * **Second step (OTP):** Turned on in the UI with a QR code for Google Authenticator or a similar app. A code works once. 8 recovery codes for a lost phone, each works once and sends an alert.
  * **Guessing:** 5 wrong tries, then waiting 1 to 15 minutes per address. Many failures, or wrong codes after the right password, send an alert. So does a login from a new address.
  * **Sessions:** Kept on the server, end after a day without use or 14 days. The UI shows who is logged in and can log all others out.
  * **Password again:** For agent keys, backups, restores and the proxy address, unless it was given in the last 10 minutes. The action goes on after it, nothing typed is lost. Five wrong ones log that browser out.
  * While OTP is off, every page reminds of it.
  * Changes that come from another website are refused.
* **Encryption Split:**
  * **Outbound Secrets & Sessions** (`WASENDER_API_KEY`, `WASENDER_WEBHOOK_SECRET`, `GREENAPI_TOKEN`, `GREENAPI_WEBHOOK_SECRET`, `Telethon StringSession`, `Pushover`, `Gmail/Outlook`, `alert_webhook_secret`): Encrypted at rest in SQLite using `FERNET_KEY` stored exclusively in `.env` (`chmod 600`). UI is `Write-Only` (shows status + last 4 chars).
  * **Inbound AI Agent Keys (`ai_agents`):** Stored as indexed `SHA-256` `key_hash` + `key_last4` for `O(1)` auth lookups, and encrypted with `FERNET_KEY` so that the message for the agent can be shown again.
* **Cloudflare rules helper:**
  * Optional, for those who use Cloudflare. Also writes a **rate limiting rule against password guessing (brute force)**, for the free plan or for paid ones.
  * Generates **2 unified Cloudflare Custom Rules**, limited to the FQDN of the instance (`/api/*` for AI agents, `/webhook/*` for message providers). Each blocks whoever is not on its list of IP addresses, CIDR ranges and AS numbers. An empty list gives no rule.
  * A save writes the rule again in its place, without loading the page. The admin copies the addresses from the page of the provider, with a link to each one, and sees which `Observed IPs` of the agents the list covers.
* **Untrusted messages:** People can write text that looks like an instruction or like a line of the transcript. Line breaks and self-chosen names are written so that they cannot imitate one.
* **Logs:** Never hold message text, names, phone numbers or keys.

---

## 7. Admin UI Structure (Platform-First Navigation)

**Technology:** Server-rendered pages (Jinja2 + HTMX) inside the FastAPI app. English and Hebrew, light and dark, PC and mobile browser.

**Home (first page):** messages collected today, state of both sources, chats waiting for approval with `Approve`/`Exclude`, agents and when they were last here, and whether the test of WasenderAPI arrived. The look: a small bridge, the WhatsApp and Telegram logos, own fonts.

1. **🟢 WhatsApp:**
   * **Chats & Categories:** Each chat is a person or a group, with a filter. A group goes by its own name or id. Filters (`Approved`, `Pending`, `Excluded`), `Approve`/`Exclude`, per-chat `retention_days`, real-time `alias` validation, `Lock Discovery` toggle, **"Preview for AI"** page (flat transcript + token estimate vs. JSON + copy), "Agents may send messages to this chat".
   * **Provider Settings:** a tab for `WasenderAPI` and one for `GREEN-API`, which of them sends, the list of planned providers, and temporary **`Raw Capture` (next 10 messages from approved chats, auto-off after an hour, kept in memory only)**.
2. **🔵 Telegram:**
   * **Chats & Categories:** Identical isolated chat management, `Lock Discovery`, and **"Preview for AI"** page.
   * **Userbot Connection:** `API_ID`/`API_HASH` setup, live auto-refreshing **QR Code Login**, 2FA prompt, live `Telethon` connection status, and `Installed vs. Latest` library badge.
3. **⚙️ Global Core:**
   * **Contacts:** Cross-platform `custom_name`, `aliases`, linked identities (`jid`/`lid`/`phone`/`tg_user_id`), and **Merge Contacts**.
   * **AI Agents:** Create/edit/disable agents, API keys stored hashed and encrypted, one ready message per agent with its key, all addresses and the background text (after the password), `User-Agent` regex, platform/category scopes, requests per minute, messages per answer, daily sending limit, per-agent `Observed IPs`, `Latency` & sent messages (without the text).
   * **Background for agents (`GET /api/context`):** One text for all agents. Part of every agent's message, so saving it changes them.
   * **Notifications Hub:** Configure Pushover, Custom Webhook, WhatsApp, Gmail SMTP + Severity Routing Matrix (`Info`/`Warning`/`Critical`) + Quiet Hours + hours of silence per connector + Test buttons.
   * **Firewall rules:** Rules to paste into Cloudflare for `/api/*`, `/webhook/*` and the login page.
   * **Address:** What is in use, public name, trusted proxy, certificate. Three questions (port, certificate check, Cloudflare) → one complete Nginx file: one port, IPv4, the addresses of Cloudflare inside, with a button that updates them.
   * **Login & security:** OTP, recovery codes, who is logged in, log out one or all others.
   * **Backups:** Daily encrypted copies, passphrase, download, restore.
   * **System (DB, Latency & Architecture):** Interactive flow diagram, SQLite size breakdown, `VACUUM` button, end-to-end latency breakdown (`Auth`, `SQLite`, `Serialize`), `My Display Name`, and "Clean up now".

---

## 8. Core API Endpoints

| Method | Endpoint | Access & Auth | Purpose |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/whatsapp/chats/{alias}/messages` | `X-API-Key` + scope + both sending switches | Send a WhatsApp text to the chat behind the alias |
| `POST` | `/api/whatsapp/chats/{alias}/files` | `X-API-Key` + scope + both sending switches | Send one file: `file_name`, `data` (base64), `caption`, `request_id` |
| `POST` | `/webhook/{provider}` | Public (Provider Signature) | Normalize & enqueue webhook events (now: `wasender`, `greenapi`) |
| `GET` | `/api/chats` | Public (`X-API-Key` + `User-Agent`) | List approved chats (optional `?platform=&category=`), scoped to agent, with `can_send` and `connector_status` |
| `GET` | `/api/{platform}/chats/{alias}/messages` | Public (`X-API-Key` + `User-Agent`) | Fetch flat transcript (`format=compact`, requires `days` or `from_date`, optional `limit`/`before_id`, includes health warning if stale) |
| `GET` | `/api/messages/{id}/media` | Public (`X-API-Key` + `User-Agent`) | WhatsApp: returns `decrypt` JSON. Telegram: Media Proxy (Binary Stream or `?format=base64`, max 15MB) |
| `GET` | `/api/context` | Public (`X-API-Key` + `User-Agent`) | Fetch global AI agent context rules and heuristics |
| `GET` | `/healthz` | Public | Says that the app is up, nothing else |
| `GET` | `/health` | The server itself, else admin login | SQLite status, `queue_size`, per-connector Watchdog array, last backup, certificate |
| `*` | `/admin/login` | Public, limited | Username, password, OTP code |
| `*` | `/admin/*` | Own login | Full Admin UI |

---

## 9. Deferred / Out of Scope for Phase 1
* **Inline `@mentions`:** Deferred from Phase 1.
* **WhatsApp Member Tag:** Undocumented in WasenderAPI webhooks; will be verified on day one via `Raw Capture`.
* **Outlook.com OAuth2 Send Flow:** Only the client ID and secret can be stored in Phase 1; full OAuth2 token exchange/send implemented in Phase 2 (Gmail SMTP covers Phase 1 email).
* **Other WhatsApp providers:** WAHA, Evolution API and Meta Cloud API are names only.
* **Sending:** No media, no Telegram, no quoting of received messages.
* **Instance name in alerts:** Not included. Use a different destination for each instance.

---

## 10. Changes Since the Locked Design (v2)

### New features
| what | why | where |
| :--- | :--- | :--- |
| Agents send WhatsApp messages by `alias` | The owner asked for it. Off by default for every agent and every chat | 5.6 |
| Several instances on one server | Two WhatsApp numbers, fully separate, each with its own FQDN | 2.2 |
| Own login with OTP | Cloudflare Access is not practical for other people | 6 |
| Installer, update script | One command each to install and to update; the update takes the latest version by itself | 2.3 |
| Script that removes an instance | Nothing is forgotten, and nothing is deleted by mistake | 2.3 |
| Encrypted daily backup and restore page | The first design had no backup | 5.5 |
| Watching the backup and the certificate | Both can fail without anybody noticing | 5.2 |

### Changed from the first design
| first design | now | why |
| :--- | :--- | :--- |
| Nginx on the same machine, required | Optional, any proxy, on any machine | The app speaks HTTPS itself |
| `User-Agent` inside the Cloudflare rule | Checked by the app | Pattern matching there needs Cloudflare's Business plan |
| Cloudflare rules for a whole domain | Only for the host name of the instance | They would have blocked other sites on the domain |
| Webhook addresses open for all providers | Only `wasender` and `greenapi` | Nothing works behind the others yet |
| `Raw Capture` of the next 10 messages | Approved chats only, in memory only, off after an hour | Raw data holds message text |
| Messages unique by the chat's external id | Unique per chat, and a chat can have several ids | WhatsApp uses a phone number and a `LID` for one person |
| Quotes as the reply gives them | The stored original, else marked `unverified` | A reply can carry a made-up quote |
| Configurable Cron for the cleanup | Every hour | Simpler |
| `connectors` table | `monitors` table, settings on the Notifications page | One place for everything about alerts |
| Hours of silence on the provider pages | On the Notifications page | Same reason |
| Outlook: OAuth callback and refresh token | Client ID and secret only | Not useful before sending exists |
| Update check for several libraries | `telethon` only | The one that breaks when it is old |
| Cloudflare One (Access) in front of the UI, and a setup wizard | Own login, everything in the UI | Works for everybody, without another service |
| "Preview for AI" as a drawer | A page of its own | Simpler, also on a phone |

### License
PolyForm Noncommercial 1.0.0: private and other noncommercial use only.

### Stricter privacy and safety
* Deleted text is overwritten in the database file, and no backup, late copy or quote brings it back.
* Excluding a chat deletes its messages at once.
* "Reply privately" does not copy text out of an excluded chat.
* A restore keeps today's decisions, refuses changed files and switches sending off.
* The app never sends a message twice by itself.

### Versions
The public repository starts at `v0.4.0`: the older history was removed for privacy.

| version | what |
| :--- | :--- |
| `v0.1.0` | Phase 1, several instances, own FQDN per instance |
| `v0.1.1` | `deploy.sh` without a version takes the latest |
| `v0.2.0` | Agents send WhatsApp messages |
| `v0.2.1` | Fixes from the code review: deleted text after a restore, half-finished updates |
| `v0.3.0` | Setup wizard over HTTPS without a tunnel, clearer guide |
| `v0.4.0` | New installer and update screens: colours, steps, plain words; the installer opens the setup and starts the app; cloning over HTTPS; general example names, a license, a removal script |
| `v0.5.0` | Own login with OTP instead of Cloudflare Access, no setup wizard, Address and Login pages, login limit rules, proxy optional |
| `v0.6.0` | Alert for a login from a new address, reminder while OTP is off, password again for keys and backups, tighter connection limits |
| `v0.6.1` | Wrong passwords inside an open browser log it out, the proxy address needs the password, new-address alerts also work right after an update |
| `v0.7.0` | New look and a Home page, one-click approve, the chats each agent reads, clearer Hebrew |
| `v0.8.0` | Home updates by itself, recovery codes, log out one browser, shorter pages, Telegram no longer loses messages after a restart or a break, fixes from a security review |
| `v0.8.1` | One address cannot use up the unfinished TLS handshakes of everybody |
| `v0.9.0` | From the first real use: the password question keeps what was typed, a clear way from a new agent to its key and the list, requests per minute for each agent, Nginx file from three questions, Cloudflare list, the WasenderAPI test shows on Home, clearer secrets |
| `v0.10.0` | A chat is a person or a group, a group is never shown as who wrote in it, people in each group with names |
| `v0.11.0` | One ready message that connects an agent: key, addresses, rules and background. Agent keys are stored encrypted |
| `v0.11.1` | Agents are told to ask before they read a chat: once, always for that chat, or no. Routines read what their definition says |
| `v0.12.0` | Firewall rules from your own lists of addresses, written again at every save, without the Gemini lookup. Telegram is connected in two clear steps. The OTP reminder can be dismissed, the chat list keeps its search, and a chat with one person is called a personal chat |
| `v0.13.0` | Playground: choose chats and a range for each, and see exactly what an agent gets. Browser tests on GitHub at every push |
| `v0.14.0` | GREEN-API as a second WhatsApp provider: one button sets it up, both can receive, one sends |
| `v0.15.0` | Agents send pictures and files. Links to GREEN-API files are renewed, and its phone is checked every 10 minutes |
| `v0.16.0` | A group shows its community, and can get a name of your own. The original stays on its page |
| `v0.17.0` | A bar and a page when a newer version is out. Chats can be deleted from the list and come back with the next message. A list of what is set up |
| `v0.18.0` | Waiting chats show their last message. A button asks for the community of a group |

### Still to be checked with real accounts
Real WhatsApp messages (edit, deletion, quote, media, "Reply privately"), sending, Telegram messages and files, every alert channel, GREEN-API with a real account, the Cloudflare rules, Nginx, and the update script on a real server.