# Using the admin pages

[← Back to the README](../README.md)

Everything here is done in the browser, at the address the [installer](../deploy/README.md) showed or at
`https://<public host name>`. The pages are in English and Hebrew.

## Home

The first page after the login: how many messages were collected today, whether WhatsApp and Telegram work,
which chats wait for your approval, and when each agent was last here. It updates by itself.

## Log in

With the username and password the installer showed. Do this first: open **Login & security** and turn on
the second step, a code from your phone. Save the recovery codes it shows, for a lost phone. The password can be changed only on the server. More:
[Your login](../deploy/README.md#your-login).

WhatsApp messages come from the internet, so the app needs a public host name for them. The page **Address**
has everything for it: [Domain name and Nginx](../deploy/README.md#domain-name-and-nginx).

## 1. Connect WhatsApp

You need an account at [WasenderAPI](https://wasenderapi.com) with your number connected, or at
[GREEN-API](https://green-api.com) (below).

1. **WhatsApp > Provider**: save a webhook secret.
2. In the WasenderAPI dashboard, set:
   - webhook address: `https://<public host name>/webhook/wasender`
   - the same webhook secret
   - events: `messages.upsert`, `messages.delete`, `messages.update`, `groups.upsert`, `groups.update`
3. Press **Simulate Incoming Message** there. Within a few seconds **Home** says that the test arrived. If it says
   that a call with a wrong secret was refused, the secret is not the same on both sides.
4. Save the WasenderAPI key on the same page if you want agents to send, WhatsApp alerts, or group names.

### GREEN-API instead of WasenderAPI, or beside it

On **WhatsApp > Message provider** choose the GREEN-API tab. Save a public host name on the **Address** page first.

1. In the [GREEN-API console](https://console.green-api.com) create an instance and connect your WhatsApp to it.
   Copy `apiUrl`, `idInstance` and `apiTokenInstance` to the page and save.
2. Press **Connect GREEN-API**. The app sets up their side by itself. Their instance restarts, which takes up
   to 5 minutes. **Check the connection** says how it is doing.

Messages come in from every connected provider, and a message that both bring is kept once. Sending, alerts and
names of groups go through one of them: a button on the page switches. To stop one, remove it on its tab.

In a private chat, GREEN-API does not say where a quoted message comes from. So a quote there shows only when the
original message is kept here.

## 2. Connect Telegram (optional)

**Telegram > Connection** has two steps. You need both, once:

1. **A key from Telegram**: get your `api_id` and `api_hash` at [my.telegram.org](https://my.telegram.org)
   under "API development tools", and save them on the page. The key alone opens no account.
2. **A scan**: press connect, and scan the QR code from inside the Telegram app on your phone (Settings >
   Devices), not with the camera. This connects your account.

 The chat with yourself is listed as "Saved Messages".

## 3. Decide which chats are read

A new chat appears under **Pending** when somebody writes in it. Until you decide, the app keeps its name, time
and number of messages, and **only its last message**, so that you see what the chat is about. A newer message
replaces it. It is deleted when you approve, exclude or delete the chat, or when its writer deletes it. Agents
never get it.

- **Approve**: one click, on Home or in the list. Messages are collected from that moment and kept 3 days.
  The chat gets a suggested *alias* (the name agents use) and the *category* `general`. Agents that may read
  `general` can read it at once, and the page tells you which.
- **Another alias, category or number of days**: click the name of the chat, before or after approving.
- **A person or a group**: the list says which it is, and can show only one kind. Approving a group collects all
  messages in it. A group goes by its own name, with its community in brackets when
  it belongs to one: "Updates (City news)". On the page of the group you can give it a name of your own; the
  original name and the community stay written there. Only WasenderAPI can tell the community: the button
  **Ask for the community** on the page of the group says what it answers. WasenderAPI tells the name only when its API key is saved.
- **Who is who**: open an approved group to see everybody who wrote in it. **Who is this?** gives somebody a name,
  or links them to a person you named before. This is only information for you and your agents: it does not
  change what is collected. In a chat with one person the same button is on its page.
- **Exclude**: nothing is stored, and what was stored is deleted.
- **Lock Discovery**: unknown chats are not even listed any more.

A message that somebody deletes in WhatsApp or Telegram is deleted here too.

**Delete** removes a chat from the list, whatever you decided about it: its messages, its settings and what is
known about it. It is not a block. When a new message arrives, the chat comes back to **Pending** and you decide
again. To keep a chat away for good, exclude it. The lists of waiting and of excluded chats can also be emptied
in one click. While the list is locked, deleted chats do not come back.

## 4. Create an agent

**AI agents > Create agent**: choose the platforms and categories it may read, and how often it may ask. The
next page has one **message for the agent** with everything in it: the address, its key, what each address
does, how to read the messages, and your background text.

1. Copy the whole message and send it to your agent.
2. It asks the agent to put the key into its secure vault. Wait until the agent says it did.
3. Delete the message from the chat with the agent, so that the key does not stay there.

The message also tells the agent to ask you before it reads a chat: only this time, always for that chat, or
no. A routine you set up there reads only the chats written in it. This is a request to the agent, not a lock:
what it can reach at all is decided by its platforms and categories here.

You can open the message again on the page of the agent, after typing your password. Write what every agent
should know about you under **Background for agents**: after you save, every message holds the new text, and
agents that are connected read it by themselves. Calling the API from your own code:
[Connecting an AI agent](agents.md).

To let it send, two more things are needed: a daily limit above 0 for the agent, and the box "Agents
may send messages to this chat" on every chat it may write to.

**Playground**: see exactly what an agent gets. Choose the agent, tick groups and personal chats, and set for
each one how many days back, or from which date, and how many messages at most. You see every answer as the
agent reads it, and about how many tokens it costs. Nothing is sent to the agent.

## 5. Alerts

**Notifications**: Pushover, Gmail, WhatsApp or your own webhook. Each channel has a test button. You
are told when a connection breaks, messages stop coming, a backup is late, the certificate ends,
somebody keeps guessing your password, or a login comes from a new address.

## 6. Protect the address

Do you use Cloudflare? **Firewall rules** writes the rules to paste there. List the addresses
your agents call from, and the addresses your message provider sends from. Save, and the rule is there to
copy. Providers that publish their addresses have a link on the page. A third rule stops password guessing.
Add a rule only when the list is complete: whoever is not on it is blocked. More: [Cloudflare](../deploy/README.md#cloudflare). Without
Cloudflare there is nothing to do here: the app and the Nginx configuration have their own limits.

While the second step of the login (OTP) is off, every page reminds you. Turn it on under **Login &
security**, or press "Got it, do not remind me".

## 7. Backups

An encrypted backup is made every day and kept for 14 days. On **Backups** you can make one, download
it and restore it. Download one now and then: a backup on the same server does not help when the server
is gone. You need the backup passphrase to open it, and it was shown only once.

After a restore, sending is off for every chat. Check the alias and the number of each chat, then allow
it again. More: [Backup by hand](../deploy/README.md#backup-by-hand),
[Restore on a new server](../deploy/README.md#restore-on-a-new-server).

## 8. Updates

Once a day the app asks GitHub whether a newer version is out. Nothing about your server is sent. When there is
one, a bar on top of every page says so. It opens a page with what is new, the command to run on the server, and
what happens then. The app never updates itself.

**System** lists what is set up and what is still missing.

## When something is wrong

You get an alert when a connection breaks, and `/api/chats` shows the state of each one. **System**
shows the database size, the speed and whether the Telegram library has a new version. The log of an
instance: `sudo journalctl -u ai-agents-msg-bridge-<name> -n 100`, and the files in its `logs/` folder.
They never hold message text.
