"""WasenderAPI payloads → our event objects. Every chat, name, number and text here is invented."""

from typing import Any

import pytest

from adapters.adapter_wasender import parse_wasender
from models.events import (
    ChatRef,
    ChatType,
    IdentifierType,
    MessageType,
    NormalizedChatTitle,
    NormalizedEdit,
    NormalizedMessage,
    NormalizedRevoke,
    Person,
    Platform,
    Quote,
)

NOW = 1_800_000_000_000
SEC = 1_799_999_000
PHONE = "972500000001"
PN = f"{PHONE}@s.whatsapp.net"
LID = "111222333@lid"
GROUP = "120363000000000001@g.us"


def key(**extra: Any) -> dict:
    """A private incoming key."""
    return {"id": "M1", "fromMe": False, "remoteJid": PN, **extra}


def item(message: Any = None, **extra: Any) -> dict:
    """One message item with a plain text unless told otherwise."""
    return {"key": key(), "message": {"conversation": "hi"} if message is None else message, **extra}


def payload(*items: Any, event: str = "messages.upsert") -> dict:
    """Wrap items the way message events arrive."""
    return {"event": event, "timestamp": SEC, "data": {"messages": list(items)}}


def parse(*items: Any) -> list:
    """Parse items as a messages.upsert."""
    return parse_wasender(payload(*items), NOW)


def one(message: Any = None, **extra: Any) -> Any:
    """Parse one item that must give exactly one event."""
    events = parse(item(message, **extra))
    assert len(events) == 1
    return events[0]


def update(message: Any, **extra: Any) -> list:
    """Parse one messages.update entry."""
    data = {"key": key(), "update": {"message": message}, **extra}
    return parse_wasender({"event": "messages.update", "timestamp": SEC, "data": data}, NOW)


def test_plain_message() -> None:
    assert one(pushName="  Dana  ") == NormalizedMessage(
        platform=Platform.WHATSAPP,
        chat=ChatRef(ChatType.PRIVATE, (PN,)),
        external_msg_id="M1",
        from_me=False,
        timestamp_ms=SEC * 1000,
        msg_type=MessageType.TEXT,
        sender=Person(((IdentifierType.JID, PN), (IdentifierType.PHONE, PHONE)), "Dana"),
        text="hi",
    )


@pytest.mark.parametrize(
    "event",
    ["messages.upsert", "messages.received", "messages-group.received", "messages-personal.received"],
)
@pytest.mark.parametrize("as_list", [True, False])
def test_message_events_take_one_or_a_list(event: str, as_list: bool) -> None:
    messages = [item()] if as_list else item()
    found = parse_wasender({"event": event, "data": {"messages": messages}}, NOW)
    assert [e.external_msg_id for e in found] == ["M1"]


@pytest.mark.parametrize("event", ["message.sent", "messages.reaction", "messages-newsletter.received", "x"])
def test_other_events_give_nothing(event: str) -> None:
    assert parse_wasender(payload(item(), event=event), NOW) == []


@pytest.mark.parametrize(
    "data",
    [{"keys": [key()]}, {"keys": key()}, {"key": key()}, [{"key": key()}]],
)
def test_delete(data: Any) -> None:
    found = parse_wasender({"event": "messages.delete", "data": data}, NOW)
    assert found == [NormalizedRevoke(Platform.WHATSAPP, ChatRef(ChatType.PRIVATE, (PN,)), "M1")]


def test_delete_with_a_plus_phone() -> None:
    data = {"keys": [{"id": "M9", "fromMe": False, "remoteJid": f"+{PHONE}"}]}
    found = parse_wasender({"event": "messages.delete", "data": data}, NOW)
    assert found == [NormalizedRevoke(Platform.WHATSAPP, ChatRef(ChatType.PRIVATE, (PN,)), "M9")]


@pytest.mark.parametrize("event", ["groups.upsert", "groups.update"])
@pytest.mark.parametrize("id_field", ["jid", "id"])
@pytest.mark.parametrize("as_list", [True, False])
def test_group_title(event: str, id_field: str, as_list: bool) -> None:
    group = {id_field: GROUP, "subject": "  Parents 4B "}
    found = parse_wasender({"event": event, "data": [group] if as_list else group}, NOW)
    assert found == [NormalizedChatTitle(Platform.WHATSAPP, ChatRef(ChatType.GROUP, (GROUP,)), "Parents 4B")]


@pytest.mark.parametrize("subject", [None, "", "   ", 5])
def test_group_without_subject(subject: Any) -> None:
    data = [{"jid": GROUP, "subject": subject}]
    assert parse_wasender({"event": "groups.update", "data": data}, NOW) == []


@pytest.mark.parametrize(
    ("remote", "chat_type", "main"),
    [
        (GROUP, ChatType.GROUP, GROUP),
        (PN, ChatType.PRIVATE, PN),
        (LID, ChatType.PRIVATE, LID),
        (PHONE, ChatType.PRIVATE, PN),
        (f"+{PHONE}", ChatType.PRIVATE, PN),
        (f"{PHONE}:4@s.whatsapp.net", ChatType.PRIVATE, PN),
        ("111222333:12@lid", ChatType.PRIVATE, LID),
    ],
)
def test_chat_ids(remote: str, chat_type: ChatType, main: str) -> None:
    event = one(key=key(remoteJid=remote))
    assert event.chat == ChatRef(chat_type, (main,))


@pytest.mark.parametrize("remote", ["1@newsletter", "status@broadcast", "abc", "", "@g.us", "@lid", None, 7])
def test_unknown_chats_are_skipped(remote: Any) -> None:
    assert parse(item(key=key(remoteJid=remote))) == []


def test_private_chat_keeps_every_id_when_incoming() -> None:
    event = one(key=key(remoteJid=LID, senderPn=f"{PHONE}:2@s.whatsapp.net", senderLid=LID))
    assert event.chat.external_ids == (LID, PN)


def test_private_chat_keeps_only_remote_jid_when_from_me() -> None:
    event = one(key=key(fromMe=True, senderPn="972500000009@s.whatsapp.net", senderLid=LID))
    assert event.chat.external_ids == (PN,)
    assert event.from_me is True
    assert event.sender is None


def test_group_chat_has_one_id() -> None:
    event = one(key=key(remoteJid=GROUP, senderPn=PN, senderLid=LID))
    assert event.chat.external_ids == (GROUP,)


def test_group_sender() -> None:
    group_key = key(
        remoteJid=GROUP,
        participant="111222333:3@lid",
        participantPn=PN,
        participantLid=LID,
        cleanedParticipantPn=PHONE,
    )
    assert one(key=group_key, pushName=" ").sender == Person(
        ((IdentifierType.JID, PN), (IdentifierType.LID, LID), (IdentifierType.PHONE, PHONE))
    )


def test_private_sender_from_cleaned_phone() -> None:
    event = one(key=key(remoteJid=LID, cleanedSenderPn=f"+{PHONE}"), pushName=3)
    assert event.sender == Person(
        ((IdentifierType.JID, PN), (IdentifierType.LID, LID), (IdentifierType.PHONE, PHONE))
    )


def test_group_without_any_sender_id() -> None:
    assert one(key=key(remoteJid=GROUP), pushName="Dana").sender is None


@pytest.mark.parametrize(
    "stamp",
    [SEC, SEC * 1000, float(SEC), str(SEC), str(SEC * 1000), {"low": SEC, "high": 0}],
)
def test_timestamp_forms(stamp: Any) -> None:
    assert one(messageTimestamp=stamp).timestamp_ms == SEC * 1000


def test_timestamp_long_with_high_word_and_signed_low() -> None:
    millis = SEC * 1000
    low = millis & 0xFFFFFFFF
    signed = low - 2**32 if low >= 2**31 else low
    assert one(messageTimestamp={"low": signed, "high": millis >> 32}).timestamp_ms == millis


def test_timestamp_falls_back_to_payload_then_now() -> None:
    assert one().timestamp_ms == SEC * 1000
    assert one(messageTimestamp=True).timestamp_ms == SEC * 1000
    found = parse_wasender({"event": "messages.upsert", "data": {"messages": item()}}, NOW)
    assert found[0].timestamp_ms == NOW


@pytest.mark.parametrize("stamp", [0, -5, NOW + 300_001, 10**400, "1e999"])
def test_timestamp_out_of_range_is_now(stamp: Any) -> None:
    assert one(messageTimestamp=stamp).timestamp_ms == NOW


def test_timestamp_slightly_ahead_is_kept() -> None:
    assert one(messageTimestamp=NOW + 300_000).timestamp_ms == NOW + 300_000


@pytest.mark.parametrize(
    "wrapper",
    [
        "ephemeralMessage",
        "viewOnceMessage",
        "viewOnceMessageV2",
        "viewOnceMessageV2Extension",
        "documentWithCaptionMessage",
        "deviceSentMessage",
    ],
)
def test_wrappers(wrapper: str) -> None:
    event = one({wrapper: {"message": {"ephemeralMessage": {"message": {"conversation": "in"}}}}})
    assert (event.msg_type, event.text) == (MessageType.TEXT, "in")


def test_unwraps_at_most_five_levels() -> None:
    message: dict = {"conversation": "deep"}
    for _ in range(5):
        message = {"ephemeralMessage": {"message": message}}
    assert one(message).text == "deep"
    assert one({"ephemeralMessage": {"message": message}}).msg_type == MessageType.OTHER


PROTO_KEY = {"id": "OLD", "remoteJid": PN}


@pytest.mark.parametrize("kind", [0, "REVOKE"])
def test_protocol_revoke(kind: Any) -> None:
    event = one({"protocolMessage": {"type": kind, "key": PROTO_KEY}})
    assert event == NormalizedRevoke(Platform.WHATSAPP, ChatRef(ChatType.PRIVATE, (PN,)), "OLD", from_me=False)


SENDER = Person(((IdentifierType.JID, PN), (IdentifierType.PHONE, PHONE)), None)


def edit_protocol(kind: Any = 14, **extra: Any) -> dict:
    """A protocolMessage that edits OLD."""
    return {
        "protocolMessage": {"type": kind, "key": PROTO_KEY, "editedMessage": {"conversation": "new"}, **extra}
    }


def edited(at: int = SEC * 1000) -> NormalizedEdit:
    """The edit of OLD we expect."""
    return NormalizedEdit(Platform.WHATSAPP, ChatRef(ChatType.PRIVATE, (PN,)), "OLD", at, "new", False, SENDER)


@pytest.mark.parametrize("kind", [14, "MESSAGE_EDIT"])
def test_protocol_edit(kind: Any) -> None:
    assert one(edit_protocol(kind)) == edited()
    assert one(edit_protocol(kind, timestampMs=str(SEC * 1000 + 7))) == edited(SEC * 1000 + 7)


@pytest.mark.parametrize(
    "protocol",
    [
        {"type": 3, "key": PROTO_KEY},
        {"type": False, "key": PROTO_KEY},
        {"key": PROTO_KEY},
        {"type": 0},
        {"type": 0, "key": {"id": ""}},
        {"type": 14, "key": PROTO_KEY},
        {"type": 14, "key": PROTO_KEY, "editedMessage": {"conversation": "  "}},
    ],
)
def test_protocol_skipped(protocol: dict) -> None:
    assert parse(item({"protocolMessage": protocol}, messageBody="body")) == []


def test_edited_message_wrapping_protocol() -> None:
    message = {"editedMessage": {"message": edit_protocol()}}
    assert one(message) == edited()
    assert update(message) == [edited()]


def test_update_with_protocol_message() -> None:
    assert update(edit_protocol()) == [edited()]


def test_update_with_new_content() -> None:
    message = {"editedMessage": {"message": {"extendedTextMessage": {"text": "new"}}}}
    assert update(message) == [
        NormalizedEdit(Platform.WHATSAPP, ChatRef(ChatType.PRIVATE, (PN,)), "M1", SEC * 1000, "new", False, SENDER)
    ]


def test_update_takes_a_list() -> None:
    data = [{"key": key(), "update": {"message": edit_protocol()}}]
    assert parse_wasender({"event": "messages.update", "timestamp": SEC, "data": data}, NOW) == [edited()]


@pytest.mark.parametrize(
    "message",
    [
        None,
        {"conversation": "not an edit"},
        {"editedMessage": {"message": {"imageMessage": {}}}},
    ],
)
def test_update_without_an_edit(message: Any) -> None:
    assert update(message) == []


def test_update_with_a_deletion() -> None:
    [event] = update({"protocolMessage": {"type": 0, "key": PROTO_KEY}})
    assert isinstance(event, NormalizedRevoke) and event.external_msg_id == "OLD"


def test_status_update_gives_nothing() -> None:
    data = {"key": key(), "update": {"status": 3}}
    assert parse_wasender({"event": "messages.update", "data": data}, NOW) == []


@pytest.mark.parametrize(
    ("message", "msg_type", "text"),
    [
        ({"conversation": " שלום\nעולם "}, MessageType.TEXT, " שלום\nעולם "),
        ({"extendedTextMessage": {"text": "link"}}, MessageType.TEXT, "link"),
        ({"imageMessage": {"caption": "cap"}}, MessageType.IMAGE, "cap"),
        ({"videoMessage": {"caption": "cap"}}, MessageType.VIDEO, "cap"),
        ({"ptvMessage": {}}, MessageType.VIDEO, None),
        ({"audioMessage": {}}, MessageType.AUDIO, None),
        ({"documentMessage": {"caption": "cap"}}, MessageType.DOCUMENT, "cap"),
        ({"stickerMessage": {}}, MessageType.STICKER, None),
        ({"locationMessage": {"name": "Park", "address": "Main 1"}}, MessageType.LOCATION, "Park, Main 1"),
        ({"liveLocationMessage": {}}, MessageType.LOCATION, None),
        ({"contactMessage": {"displayName": "Noa"}}, MessageType.CONTACT, "Noa"),
        (
            {"contactsArrayMessage": {"contacts": [{"displayName": "Noa"}, {"displayName": "Avi"}, 4]}},
            MessageType.CONTACT,
            "Noa, Avi",
        ),
        ({"pollCreationMessage": {"name": "When?"}}, MessageType.POLL, "When?"),
        ({"pollCreationMessageV2": {"name": "When?"}}, MessageType.POLL, "When?"),
        ({"pollCreationMessageV3": {"name": "When?"}}, MessageType.POLL, "When?"),
        ({"newThingMessage": {}}, MessageType.OTHER, None),
        ({"conversation": "  \n"}, MessageType.TEXT, None),
        (
            {"senderKeyDistributionMessage": {}, "messageContextInfo": {}, "imageMessage": {}},
            MessageType.IMAGE,
            None,
        ),
    ],
)
def test_types(message: dict, msg_type: MessageType, text: str | None) -> None:
    event = one(message)
    assert (event.msg_type, event.text) == (msg_type, text)


@pytest.mark.parametrize(
    "message",
    [
        {"reactionMessage": {"text": "x"}},
        {"pollUpdateMessage": {}},
        {"senderKeyDistributionMessage": {}},
        {"messageContextInfo": {}},
    ],
)
def test_types_that_are_skipped(message: dict) -> None:
    assert parse(item(message, messageBody="body")) == []


@pytest.mark.parametrize("message", [{"newThingMessage": {}}, {}])
def test_message_body_makes_unknown_or_empty_content_text(message: dict) -> None:
    event = one(message, messageBody="body")
    assert (event.msg_type, event.text) == (MessageType.TEXT, "body")


def test_missing_message() -> None:
    event = parse({"key": key(), "messageBody": "body"})[0]
    assert (event.msg_type, event.text) == (MessageType.TEXT, "body")
    assert parse({"key": key()}, {"key": key(), "messageBody": " "}, item({})) == []


def test_message_body_is_only_a_fallback() -> None:
    assert one({"imageMessage": {"caption": "cap"}}, messageBody="body").text == "cap"
    assert one({"imageMessage": {}}, messageBody="body").text == "body"


@pytest.mark.parametrize(
    "kind", ["imageMessage", "videoMessage", "audioMessage", "documentMessage", "stickerMessage"]
)
def test_media_meta(kind: str) -> None:
    kept = {
        "url": "https://example.invalid/f",
        "directPath": "/f",
        "mediaKey": "k",
        "fileSha256": "a",
        "fileEncSha256": "b",
        "mimetype": "x/y",
        "fileName": "f.bin",
        "fileLength": {"low": 3, "high": 0},
    }
    event = one({kind: {**kept, "seconds": 9, "jpegThumbnail": "zzz", "width": 4}})
    assert event.media_meta == {**kept, "duration": 9}


def test_media_meta_absent() -> None:
    assert one({"imageMessage": {"jpegThumbnail": "zzz"}}).media_meta is None
    assert one({"locationMessage": {"url": "u"}}).media_meta is None


def reply(context: Any, kind: str = "extendedTextMessage") -> NormalizedMessage:
    """Parse a reply that carries this contextInfo."""
    return one({kind: {"text": "yes", "contextInfo": context}})


def test_quote() -> None:
    context = {"stanzaId": "Q1", "participant": PN, "quotedMessage": {"conversation": " a\n\n b\tc "}}
    person = Person(((IdentifierType.JID, PN), (IdentifierType.PHONE, PHONE)))
    assert reply(context).quote == Quote("Q1", MessageType.TEXT, person, "a b c")
    assert reply(context, "imageMessage").quote == Quote("Q1", MessageType.TEXT, person, "a b c")


def test_quote_preview_is_cut() -> None:
    context = {"stanzaId": "Q1", "quotedMessage": {"imageMessage": {"caption": "x" * 61}}}
    assert reply(context).quote == Quote("Q1", MessageType.IMAGE, None, "x" * 60 + "…")
    context["quotedMessage"] = {"conversation": "x" * 60}
    assert reply(context).quote.preview == "x" * 60


def test_quote_without_quoted_message() -> None:
    assert reply({"stanzaId": "Q1"}).quote == Quote("Q1", MessageType.OTHER)


@pytest.mark.parametrize("context", [None, {}, {"stanzaId": ""}, {"stanzaId": 4}, "x", []])
def test_no_quote(context: Any) -> None:
    assert reply(context).quote is None


@pytest.mark.parametrize("bad_id", [None, "", 5, ["M1"]])
def test_item_without_id(bad_id: Any) -> None:
    assert parse(item(key=key(id=bad_id))) == []


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        "payload",
        5,
        {},
        {"event": ["messages.upsert"], "data": {}},
        {"event": "messages.upsert"},
        {"event": "messages.upsert", "data": "x"},
        {"event": "messages.upsert", "data": {"messages": "x"}},
        {"event": "messages.delete", "data": "x"},
        {"event": "messages.delete", "data": {"keys": [None, 4, "k"]}},
        {"event": "messages.update", "data": [None, 4, {"key": key(), "update": "x"}]},
        {"event": "groups.update", "data": [None, 4, {"jid": 5, "subject": "s"}]},
        payload(None, 4, "x", [], {}),
        payload({"key": "x", "message": {"conversation": "a"}}),
        payload({"key": [1], "message": {"conversation": "a"}}),
        payload(item("text", messageBody="body")),
        payload(item(5)),
        payload(item({"conversation": 5})),
        payload(item({"imageMessage": "x"})),
        payload(item({"protocolMessage": "x"})),
        payload(item({"protocolMessage": {"type": [], "key": "x"}})),
        payload(item({"protocolMessage": {"type": 14, "key": PROTO_KEY, "editedMessage": 5}})),
    ],
)
def test_odd_input_gives_nothing(bad: Any) -> None:
    assert parse_wasender(bad, NOW) == []


@pytest.mark.parametrize("stamp", [None, [], {}, "soon", "nan", {"low": "1", "high": 0}, {"low": 1}])
def test_wrong_timestamps_are_ignored(stamp: Any) -> None:
    body = {**payload(item(messageTimestamp=stamp)), "timestamp": stamp}
    assert parse_wasender(body, NOW)[0].timestamp_ms == NOW


@pytest.mark.parametrize("participant", [5, [], {}, "nobody", "1@newsletter"])
def test_wrong_participant_is_ignored(participant: Any) -> None:
    context = {"stanzaId": "Q1", "participant": participant, "quotedMessage": 5}
    assert reply(context).quote == Quote("Q1", MessageType.OTHER)
    group_key = key(remoteJid=GROUP, participant=participant, cleanedParticipantPn=participant)
    assert one(key=group_key).sender is None


def test_bad_item_beside_a_good_one() -> None:
    found = parse({"key": None}, item(), item({"conversation": []}))
    assert [e.external_msg_id for e in found] == ["M1"]


def test_repr_hides_private_values() -> None:
    secret, name = "secret words", "Secret Name"
    context = {"stanzaId": "Q1", "participant": PN, "quotedMessage": {"conversation": secret}}
    events = [
        *parse(
            item({"extendedTextMessage": {"text": secret, "contextInfo": context}}, pushName=name),
            item(edit_protocol(editedMessage={"conversation": secret})),
            item({"protocolMessage": {"type": 0, "key": PROTO_KEY}}),
        ),
        *parse_wasender({"event": "groups.update", "data": {"jid": GROUP, "subject": secret}}, NOW),
    ]
    assert len(events) == 4
    for event in events:
        assert not any(value in repr(event) for value in (secret, name, PHONE))


def test_the_editor_comes_from_the_outer_key_not_from_the_message_it_names() -> None:
    claimed = {"id": "OLD", "remoteJid": GROUP, "fromMe": True, "participant": PN}
    protocol = {"type": 14, "key": claimed, "editedMessage": {"conversation": "new"}}
    outer = {"id": "E1", "remoteJid": GROUP, "fromMe": False, "participant": LID}
    [event] = parse(item({"protocolMessage": protocol}, key=outer))
    assert (event.from_me, event.sender) == (False, Person(((IdentifierType.LID, LID),), None))


@pytest.mark.parametrize("other", [GROUP, "status@broadcast", "972599999999@s.whatsapp.net", "", 5])
def test_a_quote_from_another_chat_is_dropped(other: Any) -> None:
    """Reply privately: the quoted text belongs to a chat that may be excluded."""
    context = {"stanzaId": "Q1", "remoteJid": other, "quotedMessage": {"conversation": "secret of the group"}}
    event = one({"extendedTextMessage": {"text": "about that", "contextInfo": context}})
    assert event.text == "about that" and event.quote is None and "secret" not in repr(vars(event))


def test_a_quote_that_names_its_own_chat_is_kept() -> None:
    context = {"stanzaId": "Q1", "remoteJid": f"{PHONE}:3@s.whatsapp.net", "quotedMessage": {"conversation": "mine"}}
    assert one({"extendedTextMessage": {"text": "yes", "contextInfo": context}}).quote.preview == "mine"


@pytest.mark.parametrize("seconds", [10**400, -1, True, "5", float("inf"), 10**9])
def test_an_impossible_duration_is_dropped(seconds: Any) -> None:
    event = one({"audioMessage": {"url": "https://mmg.whatsapp.net/x", "seconds": seconds}})
    assert "duration" not in event.media_meta


def test_the_clean_phone_number_names_the_chat_too() -> None:
    """The provider's own example gives a LID and only the clean number. A reply needs the number."""
    chat = one(key=key(remoteJid=LID, senderLid=LID, cleanedSenderPn=PHONE)).chat
    assert chat.external_ids == (LID, PN)
    mine = one(key=key(remoteJid=LID, fromMe=True, cleanedSenderPn=PHONE)).chat  # that number may be my own
    assert mine.external_ids == (LID,)
