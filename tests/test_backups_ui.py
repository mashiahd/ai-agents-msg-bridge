"""The Backups screen: make, download and restore encrypted copies, and the passphrase shown once."""

import re
import sqlite3
import time

import pytest
from test_admin_ui import Document, build_client

from functions import funcs_backup
from functions.funcs_backup import BackupStore, seal
from functions.funcs_crypto import SecretBox
from functions.funcs_db import migrate
from functions.funcs_logging import setup_logging
from functions.funcs_secrets import SecretName, read_secret, save_secret
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_writer import QueueClosed, QueueFull
from routes import routes_backups

URL = "/admin/backups"
RESTORE = f"{URL}/restore"
PASSPHRASE = "correct-horse-battery-staple"
GENERATED = re.compile(r"[a-z2-9]{5}(-[a-z2-9]{5}){5}")
WRONG = "not-the-right-words"
DAY = 86400


@pytest.fixture(autouse=True)
def fast_key(monkeypatch):
    """The real key derivation is slow on purpose."""
    real = funcs_backup.Scrypt
    monkeypatch.setattr(funcs_backup, "Scrypt", lambda **values: real(**values | {"n": 2}))


@pytest.fixture
def box(settings):
    return SecretBox(settings.fernet_key)


@pytest.fixture
def ui(settings, database):
    setup_logging(settings)
    with build_client(settings) as client:
        yield client


@pytest.fixture
def passphrase(write_engine, box):
    with write_engine.begin() as connection:
        save_secret(connection, box, SecretName.BACKUP_PASSPHRASE, PASSPHRASE, now=1767225600)
    return PASSPHRASE


@pytest.fixture
def store(settings, database, box):
    return BackupStore(settings.backup_dir, settings.database_path, box)


def set_rules(write_engine, value):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.AGENT_RULES, value, now=1)


def setting(read_engine, name):
    with read_engine.connect() as connection:
        return read_settings(connection).get(name)


def page(ui, status=200, lang="en"):
    response = ui.get(URL, headers={"cookie": f"lang={lang}"})
    assert response.status_code == status, response.text
    return response.text


def log_lines(settings):
    return (settings.log_dir / "dev.log").read_text(encoding="utf-8")


def restore(ui, backup="", upload=None, passphrase=PASSPHRASE, understood="on"):
    data = {"backup": backup, "passphrase": passphrase, "understood": understood}
    return ui.post(RESTORE, data=data, files={"upload": upload} if upload else None)


def made(store, write_engine):
    """A backup that holds "before" while the live data says "after": (name, content)."""
    set_rules(write_engine, "before")
    backup = store.create()
    set_rules(write_engine, "after")
    return backup.name, store.path(backup.name).read_bytes()


def invalid_fields(response):
    return {a["id"] for _, a, _ in Document(response.text).elements if a.get("aria-invalid") == "true"}


def test_the_empty_screen_says_backups_are_off_and_copies_stay_here(ui):
    html = page(ui)
    assert "Daily backups are off" in html and 'data-testid="backups-empty"' in html
    assert "stay on this server" in html and "FERNET_KEY" in html
    assert 'data-testid="backup-reminder"' not in html
    assert not [a for a in Document(html).tags("dialog") if a.get("id") == "passphrase-dialog"]


def test_the_list_is_newest_first_with_sizes_and_labels(ui, store, passphrase):
    now = int(time.time())
    old = store.create(now - DAY)
    safety = store.create(now, safety_copy=True)
    html = page(ui)
    assert "Daily backups are on" in html and "made before a restore" in html and "KB" in html
    assert "kept for 14 days" in html
    links = [a["href"] for a in Document(html).tags("a") if a.get("href", "").endswith("/download")]
    assert links == [f"{URL}/{safety.name}/download", f"{URL}/{old.name}/download"]
    options = [a["value"] for a in Document(html).tags("option")]
    assert options == ["", safety.name, old.name]


def test_times_are_israel_time(ui, store, passphrase):
    store.create(1767225600)  # 01/01/2026 00:00 UTC
    assert "02:00 01/01/2026" in page(ui)


@pytest.mark.parametrize(("age", "warned"), [(None, True), (8, True), (7, True), (1, False)])
def test_reminder(ui, store, passphrase, write_engine, age, warned):
    store.create()
    if age is not None:
        with write_engine.begin() as connection:
            stamp = str(int(time.time()) - age * DAY)
            save_setting(connection, SettingName.BACKUP_DOWNLOADED_AT, stamp, now=1)
    html = page(ui)
    assert ('data-testid="backup-reminder"' in html) is warned
    assert ("Never downloaded" in html) is (age is None)


def test_back_up_now(ui, store, passphrase):
    response = ui.post(f"{URL}/create")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=backup_made")
    assert len(store.list()) == 1
    assert "The backup is made." in ui.get(response.headers["location"]).text


def test_back_up_now_without_a_passphrase(ui, store):
    response = ui.post(f"{URL}/create")
    assert response.status_code == 422
    assert "Make a passphrase first" in response.text and store.list() == []


def test_download_is_an_attachment_and_is_recorded(ui, store, passphrase, read_engine, settings):
    backup = store.create()
    response = ui.get(f"{URL}/{backup.name}/download")
    assert response.status_code == 200
    assert response.content == store.path(backup.name).read_bytes()
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == f'attachment; filename="{backup.name}"'
    deadline = time.monotonic() + 5
    while setting(read_engine, SettingName.BACKUP_DOWNLOADED_AT) is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert abs(int(setting(read_engine, SettingName.BACKUP_DOWNLOADED_AT)) - time.time()) < 60
    assert f"backup downloaded: {backup.name}, from testclient" in log_lines(settings)


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
def test_a_busy_queue_does_not_break_the_download(ui, store, passphrase, monkeypatch, error):
    def refuse(*_):
        raise error

    backup = store.create()
    monkeypatch.setattr(ui.app.state.write_queue, "submit", refuse)
    assert ui.get(f"{URL}/{backup.name}/download").status_code == 200


@pytest.mark.parametrize(
    "name",
    [
        "backup-20200101-000000.bak",
        "notes.txt",
        "..%2Fdata%2Fapp.db",
        "%2e%2e%2fdata%2fapp.db",
        "%252e%252e%252fdata%252fapp.db",
        "..%5Cdata%5Capp.db",
        "%2e%2e",
    ],
)
def test_only_listed_backups_can_be_downloaded(ui, store, passphrase, settings, read_engine, name):
    store.create()
    (settings.backup_dir / "notes.txt").write_text("mine")
    response = ui.get(f"{URL}/{name}/download")
    assert response.status_code == 404
    assert b"SQLite" not in response.content and b"mine" not in response.content
    assert setting(read_engine, SettingName.BACKUP_DOWNLOADED_AT) is None


def shown_passphrase(response):
    assert response.status_code == 200, response.text
    (control,) = [a for a in Document(response.text).tags("input") if a.get("id") == "passphrase"]
    value = control["value"]
    assert "readonly" in control and control["dir"] == "ltr" and GENERATED.fullmatch(value)
    assert response.text.count(value) == 1 and value not in str(response.headers)
    assert "location" not in response.headers and "set-cookie" not in response.headers
    assert response.headers.get("content-type").startswith("text/html")
    return value


def test_the_passphrase_is_shown_once(ui, read_engine, box, settings):
    response = ui.post(f"{URL}/passphrase")
    value = shown_passphrase(response)
    button = next(a for a in Document(response.text).tags("button") if "data-copy" in a)
    assert button["data-copy"] == "passphrase"
    assert "14 days" in response.text
    with read_engine.connect() as connection:
        assert read_secret(connection, box, SecretName.BACKUP_PASSPHRASE) == value
    later = page(ui)
    assert value not in later and f"ends in {value[-4:]}" in later
    assert [a for a in Document(later).tags("dialog") if a.get("id") == "passphrase-dialog"]
    logged = log_lines(settings)
    assert "backup passphrase changed, from testclient" in logged and value not in logged
    assert shown_passphrase(ui.post(f"{URL}/passphrase")) != value


def test_a_busy_queue_shows_no_passphrase(ui, read_engine, box, monkeypatch):
    async def refuse(*_):
        raise QueueFull

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    response = ui.post(f"{URL}/passphrase")
    assert response.status_code == 503 and "The app is busy" in response.text
    assert not [a for a in Document(response.text).tags("input") if "readonly" in a]


@pytest.mark.parametrize("source", ["list", "upload"])
def test_restore_brings_the_data_back(ui, store, passphrase, write_engine, read_engine, settings, source):
    name, content = made(store, write_engine)
    if source == "list":
        response = restore(ui, backup=name)
    else:
        response = restore(ui, upload=("mine.bak", content))
    assert response.status_code == 303, response.text
    assert response.headers["location"] == f"{URL}?done=restored"
    assert setting(read_engine, SettingName.AGENT_RULES) == "before"
    assert any(backup.is_safety_copy for backup in store.list())
    assert "The backup was restored." in ui.get(response.headers["location"]).text
    logged = log_lines(settings)
    assert "restore finished, from testclient" in logged and passphrase not in logged


def test_a_wrong_passphrase_changes_nothing(ui, store, passphrase, write_engine, read_engine, settings):
    name, _ = made(store, write_engine)
    response = restore(ui, backup=name, passphrase=WRONG)
    assert response.status_code == 422
    assert "does not open the backup" in response.text and WRONG not in response.text
    assert invalid_fields(response) == {"passphrase"}
    assert [a["value"] for a in Document(response.text).tags("option") if "selected" in a] == [name]
    assert setting(read_engine, SettingName.AGENT_RULES) == "after"
    logged = log_lines(settings)
    assert "restore refused (WrongPassphrase), from testclient" in logged and WRONG not in logged


def newer_backup(tmp_path):
    path = tmp_path / "newer.db"
    migrate(path)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE alembic_version SET version_num = '9999'")
    connection.close()
    return seal(path.read_bytes(), PASSPHRASE)


@pytest.mark.parametrize(
    ("content", "error", "text"),
    [
        (lambda tmp: b"junk", "NotABackup", "not a backup of this app"),
        (lambda tmp: b"", "NotABackup", "not a backup of this app"),
        (newer_backup, "NewerBackup", "newer version"),
    ],
)
def test_a_bad_file_is_refused(ui, passphrase, settings, tmp_path, content, error, text):
    response = restore(ui, upload=("x.bak", content(tmp_path)))
    assert response.status_code == 422 and text in response.text
    assert f"restore refused ({error}), from testclient" in log_lines(settings)


def test_restore_needs_a_stored_passphrase(ui, database, settings, read_engine):
    response = restore(ui, upload=("x.bak", seal(database.read_bytes(), PASSPHRASE)))
    assert response.status_code == 422
    assert "Make a passphrase on this server first" in response.text
    assert "restore refused (NoPassphrase)" in log_lines(settings)


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
def test_a_busy_queue_refuses_the_restore(ui, store, passphrase, write_engine, read_engine, monkeypatch, error):
    async def refuse(*_):
        raise error

    name, _ = made(store, write_engine)
    monkeypatch.setattr(ui.app.state.write_queue, "execute_exclusive", refuse)
    response = restore(ui, backup=name)
    assert response.status_code == 503 and "The app is busy" in response.text
    assert passphrase not in response.text
    assert setting(read_engine, SettingName.AGENT_RULES) == "after"


@pytest.mark.parametrize(
    ("change", "fields", "text"),
    [
        ({"backup": ""}, {"backup", "upload"}, "Choose a backup from the list or a file, not both"),
        ({"upload": ("x.bak", b"x")}, {"backup", "upload"}, "Choose a backup from the list or a file, not both"),
        ({"passphrase": "  "}, {"passphrase"}, "Enter the passphrase"),
        ({"understood": ""}, {"understood"}, "Tick this box"),
        ({"backup": "backup-20200101-000000.bak"}, {"backup", "upload"}, "no longer in the list"),
        ({"backup": "../data/app.db"}, {"backup", "upload"}, "no longer in the list"),
    ],
)
def test_an_incomplete_form_is_refused(ui, store, passphrase, write_engine, read_engine, change, fields, text):
    name, _ = made(store, write_engine)
    response = restore(ui, **({"backup": name} | change))
    assert response.status_code == 422 and text in response.text
    assert invalid_fields(response) == fields
    assert passphrase not in response.text
    assert setting(read_engine, SettingName.AGENT_RULES) == "after"


def test_an_empty_file_input_counts_as_no_file(ui, store, passphrase, write_engine, read_engine):
    """What a browser sends when no file was picked."""
    name, _ = made(store, write_engine)
    parts = "".join(
        f'--edge\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'
        for field, value in (("backup", name), ("passphrase", passphrase), ("understood", "on"))
    )
    parts += (
        '--edge\r\nContent-Disposition: form-data; name="upload"; filename=""\r\n'
        "Content-Type: application/octet-stream\r\n\r\n\r\n--edge--\r\n"
    )
    headers = {"content-type": "multipart/form-data; boundary=edge"}
    response = ui.post(RESTORE, content=parts.encode(), headers=headers)
    assert response.status_code == 303, response.text
    assert setting(read_engine, SettingName.AGENT_RULES) == "before"


def test_an_upload_over_the_limit_is_refused(ui, passphrase, monkeypatch):
    monkeypatch.setattr(routes_backups, "MAX_UPLOAD_BYTES", 10)
    response = restore(ui, upload=("x.bak", b"x" * 11))
    assert response.status_code == 413 and "too large" in response.text
    assert restore(ui, upload=("x.bak", b"x" * 10)).status_code == 422


def test_a_hostile_file_name_is_not_echoed(ui, passphrase):
    hostile = '<script>alert("x")</script>.bak'
    response = restore(ui, upload=(hostile, b"junk"))
    assert response.status_code == 422
    assert "<script>alert" not in response.text and "alert(" not in response.text


def test_the_restore_form(ui):
    document = Document(page(ui))
    (form,) = [f for f in document.tags("form") if f.get("action") == RESTORE]
    assert (form["method"], form["enctype"]) == ("post", "multipart/form-data")
    inputs = {a.get("name"): a for a in document.tags("input")}
    assert (inputs["passphrase"]["type"], inputs["passphrase"]["autocomplete"]) == ("password", "off")
    assert "value" not in inputs["passphrase"] and "required" in inputs["understood"]
    assert inputs["upload"]["type"] == "file"


@pytest.mark.parametrize(("lang", "text"), [("en", "Back up now"), ("he", "גבה עכשיו")])
def test_both_languages_render(ui, store, passphrase, lang, text):
    store.create()
    assert text in page(ui, lang=lang)
    response = ui.post(f"{URL}/passphrase", headers={"cookie": f"lang={lang}"})
    assert f'lang="{lang}"' in response.text
