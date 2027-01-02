"""The admin's account from the server's terminal: python -m functions.funcs_account_cli create | password | otp-off | exists

The only way to change the password. Run it as the service user, deploy/password.sh does that.
"""

import argparse
import getpass
import os
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import TextIO

from dotenv import load_dotenv
from sqlalchemy import Connection, Engine
from sqlalchemy.exc import OperationalError

from functions.funcs_account import (
    AccountError, login_lock, new_password, prepare_login, read_account, stop_otp, store_login,
)  # fmt: skip
from functions.funcs_backup import new_passphrase
from functions.funcs_config import ConfigError, load_backup_settings
from functions.funcs_crypto import SecretBox
from functions.funcs_db import SchemaOutOfDate, check_schema, create_write_engine
from functions.funcs_secrets import SecretName, save_secret, secret_status
from functions.funcs_terminal import BOLD, CYAN, RED, give_up, good, paint

ROOT = Path(__file__).resolve().parents[1]
FIRST_USERNAME = "admin"


def _terminal(may_print: bool) -> TextIO:
    """Return where secrets are shown: the terminal itself, also when the output goes to a file or another program."""
    try:
        return open("/dev/tty", "w", encoding="utf-8")
    except OSError:
        if may_print:
            return sys.stdout
        raise AccountError("there is no terminal to show the password on. Use --print to write it to the output") from None


def _show(screen: TextIO, lines: list[tuple[str, str]], note: str) -> None:
    """Show values that are never shown again."""
    print(file=screen)
    for name, value in lines:
        print(f"      {name:<20}{paint(value, BOLD + CYAN, screen)}", file=screen)
    print(f"\n  {paint(note, RED, screen)}\n", file=screen, flush=True)


def _read[Result](engine: Engine, query: Callable[[Connection], Result]) -> Result:
    """Look something up."""
    with engine.connect() as connection:
        return query(connection)


def create(engine: Engine, box: SecretBox, username: str, may_print: bool) -> None:
    """Make the account with a random password, and the backup passphrase. Does nothing when they are there."""
    now, shown = int(time.time()), []
    has_account = _read(engine, read_account) is not None
    has_passphrase = _read(engine, lambda connection: secret_status(connection, SecretName.BACKUP_PASSPHRASE)).is_set
    if has_account and has_passphrase:
        good("Your login and backup passphrase stay as they are")
        return
    screen = _terminal(may_print)  # before anything is stored: a password nobody saw is worth nothing
    password, passphrase = new_password(), new_passphrase()
    login = prepare_login(username, password)
    with engine.begin() as connection:
        if not has_account:
            store_login(connection, login, now)
            shown += [("Username", username), ("Password", password)]
        if not has_passphrase:
            save_secret(connection, box, SecretName.BACKUP_PASSPHRASE, passphrase, now)
            shown.append(("Backup passphrase", passphrase))
    _show(screen, shown, "Save these now, away from this server. They are never shown again.")


def _ask_password() -> str | None:
    """Ask for a password of the admin's own. Nothing typed: make a random one."""
    print("  Type a new password, at least 12 characters. Or press Enter, and I make a strong one for you.\n")
    typed = getpass.getpass("  New password: ")
    if not typed:
        return None
    if getpass.getpass("  The same again: ") != typed:
        raise AccountError("the two passwords are not the same")
    return typed


def change_password(database: Path, engine: Engine, username: str | None, may_print: bool) -> None:
    """Set a new password, and log everybody out. The database is locked only for the change itself."""
    account = _read(engine, read_account)
    name = username or (account.username if account else FIRST_USERNAME)
    typed = _ask_password() if sys.stdin.isatty() else None
    screen = None if typed else _terminal(may_print)
    password = typed or new_password()
    login = prepare_login(name, password)
    with login_lock(database), engine.begin() as connection:
        store_login(connection, login, int(time.time()))
    print()
    good(f"The password of {name} was changed, and everybody was logged out")
    if screen is not None:
        _show(screen, [("Username", name), ("Password", password)], "Save it now. It is never shown again.")
    if account and account.otp_enabled_at:
        print("  The second step (OTP) stays on. Lost your phone? Use --otp-off\n")


def _run(database: Path, engine: Engine, box: SecretBox, asked: argparse.Namespace) -> None:
    """Do what was asked."""
    username = asked.username.strip().lower() if asked.username else None
    if asked.action == "exists":
        sys.exit(0 if _read(engine, read_account) else 1)
    elif asked.action == "create":
        with login_lock(database):
            create(engine, box, username or FIRST_USERNAME, asked.print)
    elif asked.action == "password":
        change_password(database, engine, username, asked.print)
    else:
        with login_lock(database), engine.begin() as connection:
            stop_otp(connection)
        good("The second step (OTP) is off. The password alone opens the admin pages now")


def main() -> None:
    """Read the command line."""
    parser = argparse.ArgumentParser(prog="funcs_account_cli", allow_abbrev=False)
    parser.add_argument("action", choices=("create", "password", "otp-off", "exists"))
    parser.add_argument("--username")
    parser.add_argument("--print", action="store_true", help="show the password also without a terminal")
    asked = parser.parse_args()
    load_dotenv(ROOT / ".env")
    try:
        _, database, key = load_backup_settings(os.environ, ROOT / "config.toml")
        with closing(_Engine(database)) as opened:
            check_schema(opened.engine)
            _run(database, opened.engine, SecretBox(key), asked)
    except (ConfigError, SchemaOutOfDate, AccountError) as error:
        give_up(f"Nothing was changed: {error}")
    except OperationalError:
        give_up("Nothing was changed: the database is busy. Try again in a minute")
    except (KeyboardInterrupt, EOFError):
        print()
        give_up("Nothing was changed")


class _Engine:
    """A write engine that closes itself."""

    def __init__(self, database: Path) -> None:
        self.engine = create_write_engine(database)

    def close(self) -> None:
        """Close every connection."""
        self.engine.dispose()


if __name__ == "__main__":
    main()
