"""Telegram's own message objects become our events. The samples are invented."""

import asyncio
from datetime import UTC, datetime

import pytest
from telethon import types

from adapters.adapter_telegram import input_peer, telegram_deletions, telegram_edit, telegram_message
from integrations.integration_telegram import TelegramLink
from models.events import ChatType, IdentifierType, MessageType

AT = datetime(2026, 12, 30, 10, 0, 5, tzinfo=UTC)
USER = types.User(501, access_hash=9, first_name="Noa", last_name="Levi", username="noa_l", phone="972500000001")
GROUP = types.PeerChannel(1234567890)
PEER = types.InputPeerChannel(1234567890, 77)


def message(text="hi", peer=GROUP, sender=501, **changes):
    values = {"id": 7, "peer_id": peer, "date": AT, "message": text, "from_id": types.PeerUser(sender)}
    return types.Message(**values | changes)


def convert(item, chat=None, sender=USER, peer=PEER):
    return telegram_message(item, chat, sender, peer)


def document(mime, *attributes, ttl=None):
    file = types.Document(1, 2, b"", AT, mime, 2048, 4, list(attributes))
    return types.MessageMediaDocument(document=file, ttl_seconds=ttl)


VOICE = document("audio/ogg", types.DocumentAttributeAudio(duration=42, voice=True))
PHOTO = types.MessageMediaPhoto(photo=types.Photo(1, 2, b"", AT, [types.PhotoSize("x", 80, 80, 1000)], 4))


def test_a_group_message():
    chat = types.Channel(1234567890, "Class B2", types.ChatPhotoEmpty(), AT)
    event = convert(message(), chat)
    assert event.chat.chat_type is ChatType.GROUP and event.chat.external_ids == ("-1001234567890",)
    assert (event.chat.title, event.external_msg_id, event.text) == ("Class B2", "7", "hi")
    assert event.timestamp_ms == int(AT.timestamp() * 1000) and not event.from_me
    assert event.sender.push_name == "Noa Levi"
    assert dict(event.sender.identifiers) == {
        IdentifierType.TG_USER_ID: "501", IdentifierType.TG_USERNAME: "noa_l", IdentifierType.PHONE: "972500000001",
    }  # fmt: skip


def test_a_private_message_and_mine():
    private = message(peer=types.PeerUser(501), sender=501)
    event = convert(private, USER)
    assert event.chat.chat_type is ChatType.PRIVATE and event.chat.external_ids == ("501",)
    assert event.chat.title == "Noa Levi"
    mine = convert(message(peer=types.PeerUser(501), sender=1, out=True), USER)
    assert mine.from_me and mine.sender is None and mine.chat.external_ids == ("501",)


def test_a_sender_nobody_knows_is_still_a_person():
    assert convert(message(), sender=None).sender.identifiers == ((IdentifierType.TG_USER_ID, "501"),)
    posted = convert(message(from_id=None), sender=None)  # a channel, or an admin behind the group's name
    assert posted.sender.identifiers == ((IdentifierType.TG_USER_ID, "-1001234567890"),)
    assert convert(message(sender=502)).sender.push_name is None  # never the name of somebody else


@pytest.mark.parametrize(
    ("media", "kind", "text"),
    [
        (PHOTO, MessageType.IMAGE, "caption"),
        (VOICE, MessageType.AUDIO, "caption"),
        (document("video/mp4", types.DocumentAttributeVideo(5, 1, 1)), MessageType.VIDEO, "caption"),
        (document("application/pdf", types.DocumentAttributeFilename("a.pdf")), MessageType.DOCUMENT, "caption"),
        (document("image/webp", types.DocumentAttributeSticker("x", types.InputStickerSetEmpty())),
         MessageType.STICKER, "caption"),
        (types.MessageMediaGeo(types.GeoPoint(1, 2, 3)), MessageType.LOCATION, "caption"),
        (types.MessageMediaVenue(types.GeoPoint(1, 2, 3), "Park", "Main st", "", "", ""), MessageType.LOCATION,
         "Park, Main st"),
        (types.MessageMediaContact("1", "Dan", "Bar", "", 0), MessageType.CONTACT, "Dan Bar"),
        (types.MessageMediaDice(3, "x"), MessageType.OTHER, "caption"),
        (types.MessageMediaUnsupported(), MessageType.OTHER, "caption"),
        (types.MessageMediaWebPage(types.WebPageEmpty(1)), MessageType.TEXT, "caption"),
    ],
)  # fmt: skip
def test_kinds(media, kind, text):
    event = convert(message("caption", media=media))
    assert (event.msg_type, event.text) == (kind, text)


def test_a_poll_shows_its_question():
    poll = types.Poll(1, types.TextWithEntities("Pizza?", []), [], 0)
    media = types.MessageMediaPoll(poll, types.PollResults())
    assert (convert(message("", media=media)).msg_type, convert(message("", media=media)).text) == (
        MessageType.POLL, "Pizza?",
    )  # fmt: skip


def test_file_details_hold_no_content():
    assert convert(message("", media=VOICE)).media_meta == {
        "mimetype": "audio/ogg", "fileSize": 2048, "duration": 42, "peer": ["channel", 1234567890, 77],
    }  # fmt: skip
    named = document("application/pdf", types.DocumentAttributeFilename("list.pdf"))
    assert convert(message("", media=named)).media_meta["fileName"] == "list.pdf"


def test_no_file_is_offered_when_it_cannot_or_must_not_be_fetched():
    assert convert(message("", media=VOICE), peer=None).media_meta is None
    once = document("audio/ogg", types.DocumentAttributeAudio(3, voice=True), ttl=60)
    assert convert(message("", media=once)).media_meta is None


@pytest.mark.parametrize(
    "peer", [types.InputPeerUser(1, 2), types.InputPeerChat(3), types.InputPeerChannel(4, 5), types.InputPeerSelf()]
)
def test_an_address_survives_storage(peer):
    stored = convert(message("", media=VOICE), peer=peer).media_meta["peer"]
    assert input_peer(stored) == peer


def test_replies():
    def quote(**header):
        return convert(message(reply_to=types.MessageReplyHeader(**header))).quote

    assert quote(reply_to_msg_id=5).external_msg_id == "5"
    assert quote(reply_to_msg_id=5, quote_text="part").preview == "part"
    assert quote(reply_to_msg_id=5, forum_topic=True) is None  # just written in a topic
    assert quote(reply_to_msg_id=5, forum_topic=True, reply_to_top_id=2).external_msg_id == "5"
    assert quote(reply_to_msg_id=5, reply_to_peer_id=types.PeerUser(1)) is None


def test_edits():
    edit = telegram_edit(message("new", edit_date=AT), None, None)
    assert (edit.text, edit.external_msg_id, edit.sender.identifiers[0][1]) == ("new", "7", "501")
    assert telegram_edit(message("new", edit_date=AT, edit_hide=True), None, None) is None  # only a reaction


def test_deletions():
    unnamed = telegram_deletions([1, 2], None)
    assert [(event.chat, event.external_msg_id) for event in unnamed] == [(None, "1"), (None, "2")]
    assert telegram_deletions([1], GROUP)[0].chat.external_ids == ("-1001234567890",)


def test_an_empty_message_is_skipped():
    assert convert(message("")) is None


def test_private_parts_stay_out_of_repr():
    event = convert(message("secret words", media=VOICE), types.Channel(1, "Secret group", None, AT))
    assert "secret" not in repr(event).lower() and "Noa" not in repr(event)


def test_the_place_survives_a_restart_and_names_nobody():
    """Uses the real client, offline: it breaks here if Telethon changes what we lean on."""

    async def run():
        place = '{"account": [50, 3, 1700000000, 2], "channels": [[77, 9, 123]]}'
        link = TelegramLink(1, "a" * 32, None, place=place)
        assert not link.is_connected and link._session.write_place() == place
        fresh = TelegramLink(1, "a" * 32, None)
        assert await fresh.write_place() is None
        await fresh.close()

    asyncio.run(run())


def test_live_events_reach_the_app():
    """Feeds the real client raw updates, the way the connection does."""
    got = []

    async def deliver(found):
        got.extend(found)

    async def run():
        link = TelegramLink(1, "a" * 32, deliver)
        client = link._client
        client._mb_entity_cache.set_self_user(1, False, 5)
        client._authorized = True
        chat = types.Channel(1234567890, "Class B2", types.ChatPhotoEmpty(), AT, access_hash=77)
        for update in (
            types.UpdateNewChannelMessage(message("one"), 1, 1),
            types.UpdateEditChannelMessage(message("two", edit_date=AT), 2, 1),
            types.UpdateDeleteChannelMessages(1234567890, [7], 3, 1),
            types.UpdateDeleteMessages([8], 4, 1),
        ):
            [ready] = await client._preprocess_updates([update], [USER], [chat])
            await client._dispatch_update(ready)

    asyncio.run(run())
    assert [type(event).__name__ for event in got] == [
        "NormalizedMessage", "NormalizedEdit", "NormalizedRevoke", "NormalizedRevoke",
    ]  # fmt: skip
    assert (got[0].chat.title, got[0].sender.push_name, got[1].text) == ("Class B2", "Noa Levi", "two")
    assert got[2].chat.external_ids == ("-1001234567890",) and got[3].chat is None
