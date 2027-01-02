from sqlalchemy import insert

from functions.funcs_settings import SettingName, read_settings, save_setting
from models.tables import settings


def test_settings_round_trip_and_replace(write_engine):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.TELETHON_LATEST, "1.0", now=1)
        save_setting(connection, SettingName.TELETHON_LATEST, "2.0", now=2)
        assert read_settings(connection) == {SettingName.TELETHON_LATEST: "2.0"}


def test_no_settings_yet(read_engine):
    with read_engine.connect() as connection:
        assert read_settings(connection) == {}


def test_a_setting_from_a_newer_version_is_ignored(write_engine):
    with write_engine.begin() as connection:
        connection.execute(insert(settings).values(name="from_the_future", value="x", updated_at=1))
        assert read_settings(connection) == {}
