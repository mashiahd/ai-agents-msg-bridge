"""Settings: run flags + .env + config.toml, checked once at startup."""

import argparse
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet

LOCALHOST = "127.0.0.1"
ALL_ADDRESSES = "0.0.0.0"


class ConfigError(Exception):
    """The app cannot start with this configuration."""


class Mode(StrEnum):
    DEV = "dev"
    PROD = "prod"


@dataclass(frozen=True)
class Settings:
    """Everything the app needs to know before it starts."""

    mode: Mode
    lan: bool
    host: str
    port: int
    fernet_key: str = field(repr=False)
    database_path: Path
    log_dir: Path
    queue_max_size: int
    drain_timeout_seconds: int
    cookie_secure: bool
    tls_cert_file: Path | None
    tls_key_file: Path | None
    backup_dir: Path = Path("backups")

    @property
    def is_local_dev(self) -> bool:
        """True only for dev mode that nobody else on the network can reach."""
        return self.mode is Mode.DEV and not self.lan


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        """Raise instead of exiting, so callers decide what to do."""
        raise ConfigError(message)


def _read_flags(argv: Sequence[str]) -> tuple[Mode, bool]:
    """Return the run mode and whether dev is opened to the network."""
    parser = _Parser(prog="app.py", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("-dev", action="store_true", help="debug mode, this machine only")
    mode.add_argument("-prod", action="store_true", help="production mode, TLS required")
    parser.add_argument("-lan", action="store_true", help="with -dev: reachable from the network")
    flags = parser.parse_args(argv)
    if flags.lan and not flags.dev:
        raise ConfigError("-lan only works together with -dev")
    return Mode.DEV if flags.dev else Mode.PROD, flags.lan


def _required(env: Mapping[str, str], name: str) -> str:
    """Return an env value, or name the missing key."""
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"missing {name} in .env")
    return value


def _read_port(env: Mapping[str, str]) -> int:
    """Return PORT as a valid port number."""
    text = _required(env, "PORT")
    if not text.isdecimal() or not 1 <= int(text) <= 65535:
        raise ConfigError("PORT must be a number between 1 and 65535")
    return int(text)


def _read_fernet_key(env: Mapping[str, str]) -> str:
    """Return FERNET_KEY after checking it is usable. Never shows the value."""
    key = _required(env, "FERNET_KEY")
    try:
        Fernet(key)
    except ValueError:
        raise ConfigError("FERNET_KEY in .env is not a valid Fernet key") from None
    return key


def _read_toml(config_path: Path) -> dict[str, Any]:
    """Load config.toml."""
    try:
        return tomllib.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"no {config_path.name}: copy config.toml.example and check it") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{config_path.name} is not valid TOML: {error}") from None


def _value(config: dict[str, Any], section: str, name: str, kind: type) -> Any:
    """Return one config.toml value, checked for type. Numbers must be positive, text not empty."""
    value = config.get(section, {}).get(name)
    if type(value) is not kind or (kind is not bool and not value) or (kind is int and value < 0):
        raise ConfigError(f"config.toml [{section}] {name} is missing or not a valid {kind.__name__}")
    return value


def read_database_path(config_path: Path) -> Path:
    """Return the database path. Relative paths start at the config file."""
    return config_path.parent / _value(_read_toml(config_path), "database", "path", str)


def load_backup_settings(env: Mapping[str, str | None], config_path: Path) -> tuple[Path, Path, str]:
    """Return the backup folder, the database and the key, for making a backup outside the app."""
    config = _read_toml(config_path)
    folder = config_path.parent / _value(config, "backup", "dir", str)
    return folder, read_database_path(config_path), _read_fernet_key({k: v or "" for k, v in env.items()})


def load_settings(argv: Sequence[str], env: Mapping[str, str], config_path: Path) -> Settings:
    """Read and check the whole configuration."""
    mode, lan = _read_flags(argv)
    config = _read_toml(config_path)
    base = config_path.parent

    host = _required(env, "HOST")
    if mode is Mode.DEV and host != LOCALHOST and not lan:
        raise ConfigError(f"-dev only listens on {LOCALHOST}. Set HOST={LOCALHOST}, or add -lan on purpose")
    if lan and host == LOCALHOST:
        host = ALL_ADDRESSES

    cookie_secure = _value(config, "cookie", "secure", bool)
    if mode is Mode.PROD and not cookie_secure:
        raise ConfigError("-prod needs secure = true in config.toml [cookie]")

    cert_file = key_file = None
    if mode is not Mode.DEV:
        cert_file = base / _value(config, "tls", "cert_file", str)
        key_file = base / _value(config, "tls", "key_file", str)

    return Settings(
        mode=mode,
        lan=lan,
        host=host,
        port=_read_port(env),
        fernet_key=_read_fernet_key(env),
        database_path=base / _value(config, "database", "path", str),
        log_dir=base / _value(config, "logging", "dir", str),
        queue_max_size=_value(config, "queue", "max_size", int),
        drain_timeout_seconds=_value(config, "queue", "drain_timeout_seconds", int),
        cookie_secure=cookie_secure,
        tls_cert_file=cert_file,
        tls_key_file=key_file,
        backup_dir=base / _value(config, "backup", "dir", str),
    )
