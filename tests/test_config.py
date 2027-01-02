import pytest
from cryptography.fernet import Fernet

from functions.funcs_config import ConfigError, Mode, load_backup_settings, load_settings

CONFIG = """
[database]
path = "data/app.db"
[logging]
dir = "logs"
[backup]
dir = "backups"
[queue]
max_size = 50
drain_timeout_seconds = 7
[cookie]
secure = true
[tls]
cert_file = "tls/app.crt"
key_file = "tls/app.key"
"""


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    return path


@pytest.fixture
def env():
    return {"HOST": "127.0.0.1", "PORT": "8000", "FERNET_KEY": Fernet.generate_key().decode()}


def add_tls_files(config_file):
    folder = config_file.parent / "tls"
    folder.mkdir()
    (folder / "app.crt").write_text("cert")
    (folder / "app.key").write_text("key")


def test_reads_env_and_config_file(env, config_file):
    settings = load_settings(["-dev"], env, config_file)
    assert (settings.mode, settings.host, settings.port) == (Mode.DEV, "127.0.0.1", 8000)
    assert (settings.queue_max_size, settings.drain_timeout_seconds) == (50, 7)


def test_relative_paths_start_at_the_config_file(env, config_file):
    settings = load_settings(["-dev"], env, config_file)
    assert settings.database_path == config_file.parent / "data" / "app.db"


@pytest.mark.parametrize("argv", [[], ["-dev", "-prod"], ["-prod", "-lan"], ["-nope"], ["-setup", "-dev"], ["-prod", "-again"], ["-setup", "-lan"]])
def test_rejects_unclear_run_flags(argv, env, config_file):
    with pytest.raises(ConfigError):
        load_settings(argv, env, config_file)


@pytest.mark.parametrize("name", ["HOST", "PORT", "FERNET_KEY"])
def test_missing_env_key_is_named(name, env, config_file):
    env[name] = ""
    with pytest.raises(ConfigError, match=name):
        load_settings(["-dev"], env, config_file)


@pytest.mark.parametrize("port", ["abc", "0", "70000"])
def test_rejects_bad_port(port, env, config_file):
    with pytest.raises(ConfigError, match="PORT"):
        load_settings(["-dev"], env | {"PORT": port}, config_file)


def test_bad_fernet_key_is_rejected_without_showing_it(env, config_file):
    with pytest.raises(ConfigError) as error:
        load_settings(["-dev"], env | {"FERNET_KEY": "not-a-real-key"}, config_file)
    assert "not-a-real-key" not in str(error.value)


def test_missing_config_file_says_what_to_copy(env, tmp_path):
    with pytest.raises(ConfigError, match="config.toml.example"):
        load_settings(["-dev"], env, tmp_path / "config.toml")


@pytest.mark.parametrize("line", ["max_size = 0", 'max_size = "many"', ""])
def test_rejects_bad_queue_size(line, env, config_file):
    config_file.write_text(CONFIG.replace("max_size = 50", line))
    with pytest.raises(ConfigError, match="max_size"):
        load_settings(["-dev"], env, config_file)


def test_dev_refuses_a_public_address(env, config_file):
    with pytest.raises(ConfigError, match="127.0.0.1"):
        load_settings(["-dev"], env | {"HOST": "0.0.0.0"}, config_file)


def test_lan_opens_dev_to_the_network(env, config_file):
    assert load_settings(["-dev", "-lan"], env, config_file).host == "0.0.0.0"


def test_lan_keeps_an_explicit_address(env, config_file):
    settings = load_settings(["-dev", "-lan"], env | {"HOST": "192.168.1.5"}, config_file)
    assert settings.host == "192.168.1.5"


def test_prod_refuses_cookies_without_secure(env, config_file):
    add_tls_files(config_file)
    config_file.write_text(CONFIG.replace("secure = true", "secure = false"))
    with pytest.raises(ConfigError, match="secure"):
        load_settings(["-prod"], env, config_file)


def test_dev_accepts_cookies_without_secure(env, config_file):
    config_file.write_text(CONFIG.replace("secure = true", "secure = false"))
    assert load_settings(["-dev"], env, config_file).cookie_secure is False


@pytest.mark.parametrize("line", ["secure = 1", ""])
def test_cookie_secure_must_be_true_or_false(line, env, config_file):
    config_file.write_text(CONFIG.replace("secure = true", line))
    with pytest.raises(ConfigError, match="secure"):
        load_settings(["-dev"], env, config_file)


def test_prod_starts_with_tls_files(env, config_file):
    add_tls_files(config_file)
    settings = load_settings(["-prod"], env, config_file)
    assert settings.tls_cert_file == config_file.parent / "tls" / "app.crt"


def test_example_config_is_valid(env, tmp_path):
    from pathlib import Path

    copy = tmp_path / "config.toml"
    copy.write_text((Path(__file__).parents[1] / "config.toml.example").read_text())
    assert load_settings(["-dev"], env, copy).queue_max_size > 0


def test_prod_starts_without_a_certificate_and_makes_one(env, config_file):
    assert load_settings(["-prod"], env, config_file).tls_cert_file == config_file.parent / "tls" / "app.crt"


def test_backup_settings_need_no_run_mode(env, config_file):
    folder, database, key = load_backup_settings(env, config_file)
    assert (folder, database) == (config_file.parent / "backups", config_file.parent / "data" / "app.db")
    assert key == env["FERNET_KEY"]
