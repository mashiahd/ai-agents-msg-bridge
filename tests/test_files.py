"""Agents send files: what is accepted, how each provider gets it, and that nothing is sent twice or logged."""

import asyncio
import base64
import json
import logging

import httpx
import httpx2
import pytest
from sqlalchemy import select
from test_greenapi import ACCOUNT, BASE, TOKEN
from test_sending import API_KEY, world  # noqa: F401

from functions.funcs_outgoing_file import MAX_FILE_BYTES, TYPES, BadFile, read_file
from integrations import integration_greenapi, integration_wasender
from integrations.integration_greenapi import GreenAccount
from models.delivery import OutgoingFile
from models.events import MessageType
from models.tables import sent_messages

PDF = b"%PDF-1.7 invented words"
GREEN = GreenAccount(ACCOUNT["api_url"], ACCOUNT["instance"], TOKEN)
START = {"jpg": b"\xff\xd8\xff\xe0", "jpeg": b"\xff\xd8\xff", "png": b"\x89PNG\r\n\x1a\n", "mp4": b"\0\0\0\x18ftypmp42", "mp3": b"ID3", "ogg": b"OggS",
         "m4a": b"\0\0\0\x18ftypM4A", "pdf": b"%PDF-", "docx": b"PK\x03\x04", "xlsx": b"PK\x03\x04", "pptx": b"PK\x03\x04", "txt": "שלום".encode(), "csv": b"a,b"}  # fmt: skip


def encode(content):
    return base64.b64encode(content).decode()


@pytest.mark.parametrize("extension", list(TYPES))
def test_every_type(extension):
    file = read_file(f"My list.{extension.upper()}", encode(START[extension] + b" more"), None)
    assert (file.kind, file.mimetype) == TYPES[extension][:2] and file.content.startswith(START[extension])
    with pytest.raises(BadFile, match="content is not"):
        read_file(f"a.{extension}", encode(b"\0\xff<html>"), None)


@pytest.mark.parametrize("name", ["a.exe", "pdf", ".pdf", "a.pdf.exe", "", "../a.pdf", "a/b.pdf", "a\\b.pdf", "a\n.pdf", "a\u202efdp.pdf", " a.pdf", "x" * 97 + ".pdf"])
def test_a_bad_name(name):
    with pytest.raises(BadFile, match="file_name"):
        read_file(name, encode(PDF), None)


@pytest.mark.parametrize("data", ["", "not base64!", "data:application/pdf;base64," + encode(PDF), encode(PDF) + "\n", encode(b"%PDF-" + b"x" * MAX_FILE_BYTES)])
def test_bad_data(data):
    with pytest.raises(BadFile) as refused:
        read_file("a.pdf", data, None)
    assert "invented" not in str(refused.value)


def test_captions():
    assert read_file("a.pdf", encode(PDF), "  the list \n").caption == "the list" and read_file("a.pdf", encode(PDF), " ").caption is None
    for name, content, caption in (("a.pdf", PDF, "x" * 1025), ("a.pdf", PDF, "a\0"), ("a.mp3", b"ID3", "words")):
        with pytest.raises(BadFile, match="caption"):
            read_file(name, encode(content), caption)


# --- through the API


def post(world, alias="kita", key=None, **body):
    body = {"file_name": "list.pdf", "data": encode(PDF), "caption": "the list"} | body
    return world.client.post(f"/api/whatsapp/chats/{alias}/files", json=body, headers={"X-API-Key": key or world.key})


def test_a_file_goes_to_the_chat_once(world):
    first = post(world, request_id="r1")
    again = post(world, request_id="r1")
    assert (first.status_code, again.json()["repeated"]) == (202, True)
    [(to, file)] = world.sent
    assert (file.name, file.content, file.caption, file.kind) == ("list.pdf", PDF, "the list", MessageType.DOCUMENT)
    assert world.post(request_id="r1").json()["repeated"] is True  # a text with the same id is the same message


def test_the_limits_of_texts_hold_for_files(world):
    from functions.funcs_sending import SENDS_PER_MINUTE

    answers = [post(world).status_code for _ in range(SENDS_PER_MINUTE + 1)]
    assert answers == [202] * SENDS_PER_MINUTE + [429]
    assert world.post().status_code == 429


@pytest.mark.parametrize("alias", ["work", "gone", "nope"])
def test_out_of_scope_looks_like_not_there(world, alias):
    assert post(world, alias).status_code == 404 and world.sent == []


def test_an_agent_that_may_not_send_is_refused_before_the_file_is_read(world):
    from sqlalchemy import update

    from models.tables import ai_agents

    world.change(lambda connection: connection.execute(update(ai_agents).values(max_sends_per_day=0)))
    assert post(world, data="x" * 100).status_code == 403 and world.sent == []


@pytest.mark.parametrize(("body", "status"), [(b"{}", 422), (b"[", 422), (b'{"file_name": 5}', 422), (b"x" * 6_000_001, 413)])
def test_odd_bodies_get_a_short_answer(world, body, status):
    answer = world.client.post("/api/whatsapp/chats/kita/files", content=body, headers={"X-API-Key": world.key})
    assert answer.status_code == status and len(answer.text) < 300 and world.sent == []


def test_other_mistakes(world):
    assert post(world, file_name="a.exe").status_code == post(world, url="https://x.test").status_code == post(world, request_id="a b").status_code == 422
    assert world.client.post("/api/telegram/chats/tele/files", json={}, headers={"X-API-Key": world.key}).status_code == 422
    assert world.sent == []


def test_nothing_of_the_file_is_kept_or_logged(world, caplog, database):
    caplog.set_level(logging.DEBUG)
    post(world)
    post(world, file_name="bad.exe", data="secret-data")
    assert "list.pdf" not in caplog.text and "the list" not in caplog.text and "invented" not in caplog.text and "secret-data" not in caplog.text
    assert all(word not in path.read_bytes() for path in database.parent.iterdir() for word in (b"list.pdf", b"the list", b"invented words"))
    assert world.rows()[0].status == "accepted"
    assert "list.pdf" not in repr(read_file("list.pdf", encode(PDF), "the list"))


# --- the providers


def document(kind=MessageType.DOCUMENT, name="list.pdf", mimetype="application/pdf", caption="the list"):
    return OutgoingFile(name, PDF, kind, mimetype, caption)


def test_green_api_gets_one_form():
    asked = []

    def answer(request):
        asked.append((str(request.url), request.headers["Content-Type"], request.content))
        return httpx2.Response(200, json={"idMessage": "3EB0", "urlFile": "https://x.test/y"})

    delivery = asyncio.run(integration_greenapi.send(GREEN, "+972500000001", document(name="רשימה.pdf"), httpx2.MockTransport(answer)))
    [(url, kind, body)] = asked
    assert (delivery.result, delivery.message_id, url) == ("accepted", "3EB0", f"{BASE}/sendFileByUpload/{TOKEN}")
    assert kind.startswith("multipart/form-data") and PDF in body
    assert all(part in body for part in (b'name="chatId"', b"972500000001@c.us", b'name="caption"', b"the list", b'name="fileName"', "רשימה.pdf".encode()))


def wasender(upload, sent=None, file=None):
    """Send through WasenderAPI. Returns the delivery and what it was asked."""
    asked = []

    def answer(request):
        asked.append((request.url.path, request.headers["Content-Type"], request.content))
        reply = upload if request.url.path.endswith("/upload") else sent
        if isinstance(reply, type):
            raise reply("no", request=request)
        status, body = reply
        return httpx.Response(status, json=body)

    return asyncio.run(integration_wasender.send(API_KEY, "+972500000001", file or document(), httpx.MockTransport(answer))), asked


SENT = (200, {"success": True, "data": {"msgId": 7, "jid": "x", "status": "in_progress"}})
UPLOADED = (200, {"success": True, "publicUrl": "https://files.example.test/1"})


@pytest.mark.parametrize(
    ("file", "field"),
    [(document(), "documentUrl"), (document(MessageType.IMAGE, "a.png", "image/png"), "imageUrl"),
     (document(MessageType.VIDEO, "a.mp4", "video/mp4"), "videoUrl"), (document(MessageType.AUDIO, "a.mp3", "audio/mpeg", None), "audioUrl")],
)  # fmt: skip
def test_wasender_gets_the_file_and_then_the_link(file, field):
    delivery, [upload, send] = wasender(UPLOADED, SENT, file)
    assert (delivery.result, delivery.message_id) == ("accepted", "7")
    assert upload == ("/api/upload", file.mimetype, PDF)
    body = json.loads(send[2])
    assert send[0] == "/api/send-message" and body[field] == "https://files.example.test/1" and body["to"] == "+972500000001"
    assert body.get("text") == file.caption


@pytest.mark.parametrize(
    ("upload", "result"),
    [((401, {}), "refused"), ((413, {}), "refused"), ((429, {}), "busy"), ((500, {}), "unreachable"), ((200, {}), "refused"), ((200, []), "unreachable"),
     ((200, {"publicUrl": "http://x.test"}), "refused"), (httpx.ReadTimeout, "unreachable"), (httpx.ConnectError, "unreachable")],
)  # fmt: skip
def test_a_failed_upload_surely_sent_nothing(upload, result):
    delivery, asked = wasender(upload)
    assert delivery.result == result and len(asked) == 1


@pytest.mark.parametrize("sent", [(500, {}), httpx.ReadTimeout])
def test_after_the_upload_it_may_have_been_sent(sent):
    assert wasender(UPLOADED, sent)[0].result == "unknown"


def test_the_status_of_a_file_is_stored_like_a_text(world):
    post(world)
    with world.engine.connect() as connection:
        assert connection.execute(select(sent_messages.c.status)).all() == [("accepted",)]
