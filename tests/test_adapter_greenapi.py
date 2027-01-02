"""GREEN-API payloads → events. The shapes are those of its documentation, the contents are invented."""

import pytest

from adapters.adapter_greenapi import hides_its_source, parse_greenapi, read_state_change
from models.events import ChatType, IdentifierType, MessageType, NormalizedEdit, NormalizedMessage, NormalizedRevoke

NOW = 1_800_000_000_000
AT = 1_799_999_000
GROUP = "120363000000000001@g.us"
DANA, DANA_ID = "972500000001@c.us", "972500000001@s.whatsapp.net"
LINK = "https://sw-media.storage.greenapi.net/1101000001/607dde0a.jpg"
SECRET_TEXT = "said in an excluded group"


def payload(content, chat=DANA, kind="incomingMessageReceived", **sender):
    sender = {"chatId": chat, "sender": DANA, "chatName": "Class B", "senderName": "Dana", "senderContactName": ""} | sender
    instance = {"idInstance": 1101000001, "wid": "972500000009@c.us", "typeInstance": "whatsapp"}
    return {"typeWebhook": kind, "instanceData": instance, "timestamp": AT, "idMessage": "ABC1", "senderData": sender, "messageData": content}


def text(words="hello"):
    return {"typeMessage": "textMessage", "textMessageData": {"textMessage": words}}


def file(kind, **values):
    data = {"downloadUrl": LINK, "caption": "", "fileName": "x.bin", "jpegThumbnail": "THUMB", "mimeType": "image/jpeg"}
    return {"typeMessage": kind, "fileMessageData": data | values}


def one(content, **values):
    [event] = parse_greenapi(payload(content, **values), NOW)
    return event


def test_a_text_from_a_person():
    event = one(text(), senderContactName="Dana, Noa's mother")
    assert (event.external_msg_id, event.from_me, event.timestamp_ms, event.msg_type, event.text) == ("ABC1", False, AT * 1000, MessageType.TEXT, "hello")
    assert (event.chat.chat_type, event.chat.external_ids, event.chat.title) == (ChatType.PRIVATE, (DANA_ID,), "Dana, Noa's mother")
    assert event.sender.identifiers == ((IdentifierType.JID, DANA_ID), (IdentifierType.PHONE, "972500000001"))
    assert event.sender.push_name == "Dana"


def test_a_text_in_a_group_brings_the_name_of_the_group():
    event = one(text(), chat=GROUP)
    assert (event.chat.chat_type, event.chat.external_ids, event.chat.title) == (ChatType.GROUP, (GROUP,), "Class B")
    assert event.sender.push_name == "Dana"


def test_a_person_known_by_a_lid_and_a_number_is_one_chat():
    event = one(text(), chat="155508384256027@lid")
    assert event.chat.external_ids == ("155508384256027@lid", DANA_ID)
    assert {kind for kind, _ in event.sender.identifiers} == {IdentifierType.LID, IdentifierType.JID, IdentifierType.PHONE}


@pytest.mark.parametrize("kind", ["outgoingMessageReceived", "outgoingAPIMessageReceived"])
def test_my_own_message(kind):
    content = {"typeMessage": "extendedTextMessage", "extendedTextMessageData": {"text": "from me"}}
    event = one(content, kind=kind, sender="972500000009@c.us", chatName="Dana")
    assert (event.from_me, event.sender, event.text) == (True, None, "from me")
    assert (event.chat.external_ids, event.chat.title) == ((DANA_ID,), "Dana")


@pytest.mark.parametrize("name", ["972500000001", "+972 50-000-0001", DANA, "", None, 5])
def test_a_number_is_not_a_name(name):
    assert one(text(), senderContactName=name).chat.title is None


@pytest.mark.parametrize(
    ("content", "kind", "words"),
    [
        ({"typeMessage": "extendedTextMessage", "extendedTextMessageData": {"text": "a link", "title": "T"}}, "text", "a link"),
        (file("imageMessage", caption="a photo"), "image", "a photo"),
        (file("videoMessage"), "video", None),
        (file("audioMessage"), "audio", None),
        (file("documentMessage"), "document", None),
        (file("stickerMessage"), "sticker", None),
        ({"typeMessage": "locationMessage", "locationMessageData": {"nameLocation": "School", "address": "1 Main St"}}, "location", "School, 1 Main St"),
        ({"typeMessage": "contactMessage", "contactMessageData": {"displayName": "Avi", "vcard": "V"}}, "contact", "Avi"),
        ({"typeMessage": "contactsArrayMessage", "messageData": {"contacts": [{"displayName": "Avi"}, {"displayName": "Noa"}, 5]}}, "contact", "Avi, Noa"),
        ({"typeMessage": "pollMessage", "pollMessageData": {"name": "When?", "options": []}}, "poll", "When?"),
        ({"typeMessage": "groupInviteMessage", "groupInviteMessageData": {"groupName": "G"}}, "other", None),
        ({"typeMessage": "somethingNew"}, "other", None),
        (text("{{SWE001}}"), "other", None),
    ],
)  # fmt: skip
def test_every_kind(content, kind, words):
    event = one(content)
    assert (event.msg_type.value, event.text) == (kind, words)


def test_a_file_keeps_its_link_and_never_its_thumbnail():
    assert one(file("imageMessage")).media_meta == {"downloadUrl": LINK, "chatId": DANA, "mimetype": "image/jpeg"}
    assert one(file("documentMessage", fileName="list.pdf")).media_meta["fileName"] == "list.pdf"


@pytest.mark.parametrize("link", ["", None, "http://sw-media.storage.greenapi.net/x", "https://localhost/x", "https://a.b.com:8443/x",
                                  "https://me@evil.com/x", "https://1.2.3.4/x", "https://a.b.com//x", "https://a.b.com/\n", "{{SWE002}}"])  # fmt: skip
def test_an_odd_link_is_not_kept(link):
    assert one(file("imageMessage", downloadUrl=link)).media_meta is None


def reply(**quoted):
    target = {"stanzaId": "OLD1", "participant": "972500000002@c.us"}
    return {
        "typeMessage": "quotedMessage",
        "extendedTextMessageData": {"text": "my answer"} | target,
        "quotedMessage": target | {"typeMessage": "textMessage", "textMessage": SECRET_TEXT} | quoted,
    }


def test_a_reply_in_a_group_shows_what_it_answers():
    quote = one(reply(), chat=GROUP).quote
    assert (quote.external_msg_id, quote.msg_type, quote.preview) == ("OLD1", MessageType.TEXT, SECRET_TEXT)
    assert quote.sender.identifiers[0] == (IdentifierType.JID, "972500000002@s.whatsapp.net")
    photo = one(reply(typeMessage="imageMessage", textMessage=None, caption="a cat"), chat=GROUP).quote
    assert (photo.msg_type, photo.preview) == (MessageType.IMAGE, "a cat")


def test_a_reply_to_a_person_never_carries_the_quoted_text():
    """"Reply privately" quotes a group, which may be excluded, and the payload does not say so."""
    event = one(reply())
    assert event.text == "my answer" and event.quote.external_msg_id == "OLD1"
    assert (event.quote.preview, event.quote.sender, event.quote.msg_type) == (None, None, MessageType.OTHER)
    assert SECRET_TEXT not in f"{event.text}{event.quote}{event.media_meta}"
    assert hides_its_source(payload(reply())) and not hides_its_source(payload(reply(), chat=GROUP)) and not hides_its_source(payload(text()))


def test_an_edit_and_a_deletion_name_the_first_message():
    edit = one({"typeMessage": "editedMessage", "editedMessageData": {"textMessage": "better", "stanzaId": "OLD1"}}, chat=GROUP)
    assert isinstance(edit, NormalizedEdit) and (edit.external_msg_id, edit.text, edit.from_me, edit.edited_at_ms) == ("OLD1", "better", False, AT * 1000)
    assert edit.sender.identifiers[0] == (IdentifierType.JID, DANA_ID)
    gone = {"typeMessage": "deletedMessage", "deletedMessageData": {"stanzaId": "OLD1"}}
    assert one(gone) == NormalizedRevoke(edit.platform, one(text()).chat, "OLD1", from_me=False)
    assert one(gone, kind="outgoingMessageReceived").from_me is True


@pytest.mark.parametrize("content", [
    {"typeMessage": "reactionMessage", "extendedTextMessageData": {"text": "👍"}, "quotedMessage": {"stanzaId": "OLD1"}},
    {"typeMessage": "pollUpdateMessage"}, {"typeMessage": "deletedMessage"}, {"typeMessage": "editedMessage", "editedMessageData": {"stanzaId": "X"}},
    {}, None, [], {"typeMessage": 5},
])  # fmt: skip
def test_nothing_to_keep(content):
    assert parse_greenapi(payload(content), NOW) == []


@pytest.mark.parametrize("chat", ["status@broadcast", "1203@newsletter", "", None, 5, "@c.us", "abc@c.us", f"{GROUP}x"])
def test_other_places_are_ignored(chat):
    assert parse_greenapi(payload(text(), chat=chat), NOW) == []


@pytest.mark.parametrize("odd", [None, [], "x", {}, {"typeWebhook": "outgoingMessageStatus"}, {"typeWebhook": ["x"]},
                                 {"typeWebhook": "incomingMessageReceived"}, {"typeWebhook": "incomingMessageReceived", "senderData": 5, "messageData": 5}])  # fmt: skip
def test_odd_payloads_are_skipped(odd):
    assert parse_greenapi(odd, NOW) == [] and read_state_change(odd) is None and hides_its_source(odd) is False


@pytest.mark.parametrize("at", [None, "x", -5, 0, True, 99_999_999_999])
def test_an_impossible_time_becomes_now(at):
    event, = parse_greenapi(payload(text()) | {"timestamp": at}, NOW)
    assert isinstance(event, NormalizedMessage) and event.timestamp_ms == NOW


def test_a_state():
    assert read_state_change({"typeWebhook": "stateInstanceChanged", "timestamp": AT, "stateInstance": "notAuthorized"}) == ("notAuthorized", AT)
    assert read_state_change({"typeWebhook": "stateInstanceChanged", "timestamp": "x", "stateInstance": "authorized"}) is None
