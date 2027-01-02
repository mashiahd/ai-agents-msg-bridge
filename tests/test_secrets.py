import pytest
from cryptography.fernet import Fernet

from functions.funcs_crypto import SecretBox, SecretUnreadable
from functions.funcs_secrets import SecretName, delete_secret, read_secret, save_secret, secret_status

NAME = SecretName.WASENDER_API_KEY
VALUE = "wasender-key-with-צה\"ל-1234"


@pytest.fixture
def box():
    return SecretBox(Fernet.generate_key().decode())


def test_secret_round_trip(write_engine, box):
    with write_engine.begin() as connection:
        save_secret(connection, box, NAME, VALUE, now=1000)
        assert read_secret(connection, box, NAME) == VALUE


def test_secret_is_not_readable_in_the_database_files(write_engine, box, database):
    with write_engine.begin() as connection:
        save_secret(connection, box, NAME, VALUE, now=1000)
    stored = b"".join(path.read_bytes() for path in database.parent.iterdir())
    assert b"wasender-key-with" not in stored


def test_saving_again_replaces_the_value(write_engine, box):
    with write_engine.begin() as connection:
        save_secret(connection, box, NAME, VALUE, now=1000)
        save_secret(connection, box, NAME, "another-long-key-9999", now=2000)
        assert read_secret(connection, box, NAME) == "another-long-key-9999"
        assert secret_status(connection, NAME).updated_at == 2000


def test_status_shows_only_the_last_four_characters(write_engine, box):
    with write_engine.begin() as connection:
        save_secret(connection, box, NAME, VALUE, now=1000)
        status = secret_status(connection, NAME)
    assert (status.is_set, status.last4) == (True, "1234")


def test_status_of_a_short_secret_shows_nothing_of_it(write_engine, box):
    with write_engine.begin() as connection:
        save_secret(connection, box, NAME, "abc123", now=1000)
        assert secret_status(connection, NAME).last4 == ""


def test_missing_secret(write_engine, box):
    with write_engine.begin() as connection:
        assert read_secret(connection, box, NAME) is None
        assert secret_status(connection, NAME).is_set is False


def test_empty_secret_is_rejected(write_engine, box):
    with write_engine.begin() as connection, pytest.raises(ValueError):
        save_secret(connection, box, NAME, "", now=1000)


def test_deleted_secret_is_gone(write_engine, box):
    with write_engine.begin() as connection:
        save_secret(connection, box, NAME, VALUE, now=1000)
        delete_secret(connection, NAME)
        assert read_secret(connection, box, NAME) is None


def test_wrong_key_fails_clearly_and_reveals_nothing(write_engine, box):
    other = SecretBox(Fernet.generate_key().decode())
    with write_engine.begin() as connection:
        save_secret(connection, box, NAME, VALUE, now=1000)
        with pytest.raises(SecretUnreadable, match="FERNET_KEY"):
            read_secret(connection, other, NAME)
