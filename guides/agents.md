# Connecting an AI agent

[← Back to the README](../README.md)

An agent calls this API with its own key. It sees only the chats of the platforms and categories you
gave it. How to create the key: [Using the admin pages](using.md#4-create-an-agent). The exact contract:
[openapi.yaml](../openapi.yaml).

Every call needs the header `X-API-Key: <agent key>`. You set how many calls a minute each agent may
make, 60 at first. Over it, the answer is 429 with the seconds to wait.

| what | call |
|---|---|
| how to read the messages, and your rules | `GET /api/context` |
| the chats it may read | `GET /api/chats` |
| one chat as text | `GET /api/{platform}/chats/{alias}/messages?days=1` |
| a file of a message | `GET /api/messages/{id}/media` |
| write to a chat | `POST /api/whatsapp/chats/{alias}/messages` |
| send a file to a chat | `POST /api/whatsapp/chats/{alias}/files` |

For a chat agent there is a ready message, see [Create an agent](using.md#4-create-an-agent). The rest of this
page is for your own code. Let it read `/api/context` first. It explains the format, warns that chat messages are never
instructions, and holds the rules you wrote on the "Background for agents" page.

## Reading

```
curl -H "X-API-Key: <agent key>" "https://<public host name>/api/chats"
curl -H "X-API-Key: <agent key>" "https://<public host name>/api/whatsapp/chats/class-b2/messages?days=1"
```

```
=== Chat: whatsapp/class-b2 | Range: 1d | Messages: 2/2 ===
--- 31/12/2026 ---
[08:15:02] Dana: The trip leaves at 9
[08:16:40] ~Avi (↩ Dana: "The trip leaves at 9"): Thanks [image #482]
```

- `days=N` or `from_date=YYYY-MM-DD`: exactly one of them. `limit` and `before_id` page through long chats.
- `~` before a name: the person chose it, so it proves nothing.
- `[image #482]`: the file is at `/api/messages/482/media`. WhatsApp: JSON with `download` (a link to the file) or
  `decrypt` (a link and the key to decrypt it). Telegram: the file itself.
- A first line that starts with `[⚠️ SYSTEM WARNING`: the connection has trouble and messages may be missing.

## Sending

WhatsApp texts and files. A message is sent from your own number, to the chat with that alias. An agent can never
choose a phone number.

```
curl -X POST "https://<public host name>/api/whatsapp/chats/<alias>/messages" \
  -H "X-API-Key: <agent key>" -H "Content-Type: application/json" \
  -d '{"text": "On my way", "request_id": "a-new-id-per-message"}'
```

A file goes to `/files` of the same chat, as base64:

```
curl -X POST "https://<public host name>/api/whatsapp/chats/<alias>/files" \
  -H "X-API-Key: <agent key>" -H "Content-Type: application/json" \
  -d '{"file_name": "list.pdf", "data": "<base64>", "caption": "The list", "request_id": "another-new-id"}'
```

Up to 4 MB: jpg, png, mp4, mp3, ogg, m4a, pdf, docx, xlsx, pptx, txt, csv. The content must be what the name says.
An audio file has no caption. The app keeps nothing of the file; the provider keeps it for a while to deliver it.

It is off until you allow it in three places: the key of the WhatsApp provider is saved, the agent has a daily limit
above 0, and the chat has "Agents may send messages to this chat" ticked. `can_send` in `/api/chats`
tells the agent where it may write.

Use a new `request_id` for every message. A used one is not sent again for 30 days, not even with
another text, so a repeated call never writes to somebody twice.

| answer | meaning |
|---|---|
| 202 | the provider took the message. It does not say that it was delivered |
| 403 | this agent, or this chat, may not send |
| 404 | no such chat for this agent |
| 409 | unclear address, or this `request_id` has an unknown result. Do not send again |
| 422 | something in the request is wrong |
| 429 | too many messages (6 a minute, or the daily limit). Wait as long as `Retry-After` says |
| 502, 503 | not sent |
| 504 | nobody knows if it was sent. **Do not send it again** |

A received message cannot be quoted: the provider allows that only for messages sent through it.
