"""The admin's account: one username, a password, an optional second step (OTP), and who is logged in."""

import base64
import fcntl
import hashlib
import hmac
import re
import secrets
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import Connection, Row, delete, insert, select, update
from sqlalchemy.dialects.sqlite import insert as upsert

from functions.funcs_crypto import SecretBox
from functions.funcs_secrets import SecretName, delete_secret, read_secret, save_secret
from functions.funcs_settings import SettingName
from models.tables import admin_account, admin_addresses, admin_sessions, settings

USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,31}")
MIN_PASSWORD, MAX_PASSWORD = 12, 128
PASSWORD_LETTERS = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # none that look alike
SCRYPT_LOG_N, SCRYPT_R, SCRYPT_P = 15, 8, 3  # 32 MB and about 0.2 s a try
IDLE_SECONDS = 24 * 3600
LONGEST_SECONDS = 14 * 24 * 3600
SEEN_EVERY_SECONDS = 300
MAX_USER_AGENT = 200
KEPT_ADDRESSES = 100
OTP_STEP_SECONDS = 30
OTP_CODE = re.compile(r"[0-9]{6}")
RECOVERY_CODES, RECOVERY_DIGITS = 8, 12  # digits only: phones show a number pad for the code field
_DUMMY = "scrypt$15$8$3$" + base64.b64encode(b"0" * 16).decode() + "$" + base64.b64encode(b"0" * 32).decode()


class AccountError(ValueError):
    """The username or password cannot be used. The text says why."""


@dataclass(frozen=True)
class Account:
    """What is known about the admin. The password hash stays in the database."""

    username: str
    password_changed_at: int
    otp_enabled_at: int | None


@dataclass(frozen=True)
class Session:
    """One browser that is logged in."""

    token_hash: str
    created_at: int
    last_seen_at: int
    address: str
    user_agent: str
    otp_on: bool = False
    remind_otp: bool = True  # False: the admin asked not to be told that OTP is off


@contextmanager
def login_lock(database: Path) -> Iterator[None]:
    """Keep the command on the server and a restore apart: both write who may log in, from two processes."""
    with open(database.with_name(database.name + ".login-lock"), "a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def new_password() -> str:
    """Make a random password that is easy to copy by hand: 5 groups of 5 letters, about 145 bits."""
    return "-".join("".join(secrets.choice(PASSWORD_LETTERS) for _ in range(5)) for _ in range(5))


def _scrypt(password: str, salt: bytes, log_n: int, r: int, p: int) -> bytes:
    """Hash a password. Slow and hungry for memory on purpose."""
    return hashlib.scrypt(
        password.encode("utf-8", "surrogatepass"), salt=salt, n=2**log_n, r=r, p=p, dklen=32, maxmem=2**27
    )


def hash_password(password: str) -> str:
    """Return what is stored: the way it was hashed, the salt and the hash."""
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_LOG_N, SCRYPT_R, SCRYPT_P)
    parts = (SCRYPT_LOG_N, SCRYPT_R, SCRYPT_P, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())
    return "$".join(["scrypt", *map(str, parts)])


def is_password(password: str, stored: str) -> bool:
    """Compare a password with a stored hash, in constant time."""
    _, log_n, r, p, salt, digest = stored.split("$")
    found = _scrypt(password, base64.b64decode(salt), int(log_n), int(r), int(p))
    return hmac.compare_digest(found, base64.b64decode(digest))


def _row(connection: Connection) -> Row | None:
    """Return the only account."""
    return connection.execute(select(admin_account)).one_or_none()


def read_account(connection: Connection) -> Account | None:
    """Return the account, or None when nobody made one yet."""
    row = _row(connection)
    return None if row is None else Account(row.username, row.password_changed_at, row.otp_enabled_at)


def read_login(connection: Connection) -> tuple[str, str, int]:
    """Return the username, the hash to compare with and when it was set. Without an account: ones that never fit, but take as long."""
    row = _row(connection)
    return ("", _DUMMY, 0) if row is None else (row.username, row.password_hash, row.password_changed_at)


@dataclass(frozen=True)
class NewLogin:
    """A checked username and a hashed password, ready to store."""

    username: str
    password_hash: str = field(repr=False)


def prepare_login(username: str, password: str) -> NewLogin:
    """Check a username and password, and hash. Slow, so do it before the database is locked."""
    if not USERNAME.fullmatch(username):
        raise AccountError("a username has 2 to 32 characters: a-z, 0-9, dot, _ or -, and starts with a letter or digit")
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise AccountError(f"a password has {MIN_PASSWORD} to {MAX_PASSWORD} characters")
    return NewLogin(username, hash_password(password))


def store_login(connection: Connection, login: NewLogin, now: int) -> None:
    """Make the account, or change its name and password. Everybody is logged out."""
    values = {"username": login.username, "password_hash": login.password_hash, "password_changed_at": now}
    connection.execute(
        upsert(admin_account).values(id=1, **values).on_conflict_do_update(index_elements=["id"], set_=values)
    )
    connection.execute(delete(admin_sessions))


# --- who is logged in


def hash_token(token: str) -> str:
    """Tokens are random and long, so a fast hash is enough. Only the hash is stored."""
    return hashlib.sha256(token.encode("utf-8", "surrogateescape")).hexdigest()


def open_session(connection: Connection, address: str, user_agent: str, now: int) -> str:
    """Log a browser in. Returns the token for its cookie."""
    token = secrets.token_urlsafe(32)
    connection.execute(
        insert(admin_sessions).values(
            token_hash=hash_token(token), created_at=now, last_seen_at=now, address=address,
            user_agent=user_agent[:MAX_USER_AGENT],
        )  # fmt: skip
    )
    return token


def is_new_address(connection: Connection, group: str, now: int) -> bool:
    """Remember where a login came from. True: never seen before, and not the very first login."""
    known = set(connection.scalars(select(admin_addresses.c.address)))
    connection.execute(
        upsert(admin_addresses)
        .values(address=group, last_login_at=now)
        .on_conflict_do_update(index_elements=["address"], set_={"last_login_at": now})
    )
    latest = select(admin_addresses.c.address).order_by(admin_addresses.c.last_login_at.desc()).limit(KEPT_ADDRESSES)
    connection.execute(delete(admin_addresses).where(admin_addresses.c.address.not_in(latest)))
    return bool(known) and group not in known


def list_addresses(connection: Connection) -> list[str]:
    """Return where logins came from, the latest last."""
    return list(connection.scalars(select(admin_addresses.c.address).order_by(admin_addresses.c.last_login_at)))


def _alive(now: int):
    """Sessions that were used lately and are not too old."""
    return (admin_sessions.c.last_seen_at > now - IDLE_SECONDS) & (admin_sessions.c.created_at > now - LONGEST_SECONDS)


def find_session(connection: Connection, token: str, now: int) -> Session | None:
    """Return the session behind a cookie, if it is still good."""
    query = select(admin_sessions).where(admin_sessions.c.token_hash == hash_token(token), _alive(now))
    row = connection.execute(query).one_or_none()
    if row is None:
        return None
    otp_on = connection.scalar(select(admin_account.c.otp_enabled_at)) is not None
    choice = connection.scalar(select(settings.c.value).where(settings.c.name == SettingName.OTP_REMINDER.value))
    return Session(**row._mapping, otp_on=otp_on, remind_otp=choice != "off")


def note_seen(connection: Connection, token_hash: str, now: int) -> None:
    """Remember that a session is in use."""
    connection.execute(
        update(admin_sessions).where(admin_sessions.c.token_hash == token_hash).values(last_seen_at=now)
    )


def list_sessions(connection: Connection, now: int) -> list[Session]:
    """Return everybody who is logged in, last seen first."""
    query = select(admin_sessions).where(_alive(now)).order_by(admin_sessions.c.last_seen_at.desc())
    return [Session(**row._mapping) for row in connection.execute(query)]


def close_session(connection: Connection, token_hash: str) -> None:
    """Log one browser out."""
    connection.execute(delete(admin_sessions).where(admin_sessions.c.token_hash == token_hash))


def close_other_sessions(connection: Connection, keep: str) -> None:
    """Log everybody out but one."""
    connection.execute(delete(admin_sessions).where(admin_sessions.c.token_hash != keep))


def delete_old_sessions(connection: Connection, now: int) -> None:
    """Forget sessions that ended."""
    connection.execute(delete(admin_sessions).where(~_alive(now)))


# --- the second step: a code from an authenticator app (TOTP, RFC 6238)


def _code(secret: str, step: int) -> str:
    """Return the code of one 30-second step."""
    digest = hmac.digest(base64.b32decode(secret), struct.pack(">Q", step), "sha1")
    start = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[start : start + 4])[0] & 0x7FFFFFFF) % 10**6:06d}"


def matching_step(secret: str, code: str, now: int, used: int | None) -> int | None:
    """Return the step a code belongs to: this one, or one before or after, as clocks differ. A used code is refused."""
    if not OTP_CODE.fullmatch(code):
        return None
    current = now // OTP_STEP_SECONDS
    for step in (current, current - 1, current + 1):
        if hmac.compare_digest(_code(secret, step), code) and (used is None or step > used):
            return step
    return None


def new_otp_secret() -> str:
    """Make a secret for the authenticator app. It is stored only once the app gave a right code."""
    return base64.b32encode(secrets.token_bytes(20)).decode()


def check_otp(connection: Connection, box: SecretBox, code: str, now: int) -> bool:
    """Say whether a code is right, and use it up. Runs in the one writer, so a code never works twice."""
    if len(code) == RECOVERY_DIGITS:
        return _use_recovery_code(connection, box, code, now)
    row, secret = _row(connection), read_secret(connection, box, SecretName.ADMIN_OTP)
    if row is None or secret is None:
        return False
    step = matching_step(secret, code, now, row.otp_last_step)
    if step is None:
        return False
    connection.execute(update(admin_account).values(otp_last_step=step))
    return True


def _recovery_codes(connection: Connection, box: SecretBox) -> list[str]:
    """Return the codes that still work."""
    return (read_secret(connection, box, SecretName.ADMIN_RECOVERY) or "").split()


def count_recovery_codes(connection: Connection, box: SecretBox) -> int:
    """Return how many codes still work."""
    return len(_recovery_codes(connection, box))


def replace_recovery_codes(connection: Connection, box: SecretBox, now: int) -> list[str]:
    """Make new codes. The old ones stop working."""
    codes = [f"{secrets.randbelow(10**RECOVERY_DIGITS):0{RECOVERY_DIGITS}d}" for _ in range(RECOVERY_CODES)]
    save_secret(connection, box, SecretName.ADMIN_RECOVERY, " ".join(codes), now)
    return codes


def _use_recovery_code(connection: Connection, box: SecretBox, code: str, now: int) -> bool:
    """Say whether a code for a lost phone is right, and use it up."""
    codes, typed = _recovery_codes(connection, box), code.encode("utf-8", "replace")
    left = [stored for stored in codes if not hmac.compare_digest(stored.encode(), typed)]
    if len(left) == len(codes):
        return False
    if left:
        save_secret(connection, box, SecretName.ADMIN_RECOVERY, " ".join(left), now)
    else:
        delete_secret(connection, SecretName.ADMIN_RECOVERY)
    return True


def enable_otp(connection: Connection, box: SecretBox, secret: str, step: int, now: int) -> None:
    """Turn OTP on. `step`: the code that proved it, which is used up now."""
    save_secret(connection, box, SecretName.ADMIN_OTP, secret, now)
    connection.execute(update(admin_account).values(otp_enabled_at=now, otp_last_step=step))
    _forget_reminder_choice(connection)


def stop_otp(connection: Connection) -> None:
    """Turn OTP off."""
    connection.execute(update(admin_account).values(otp_enabled_at=None, otp_last_step=None))
    delete_secret(connection, SecretName.ADMIN_OTP)
    delete_secret(connection, SecretName.ADMIN_RECOVERY)
    _forget_reminder_choice(connection)


def _forget_reminder_choice(connection: Connection) -> None:
    """A change of OTP brings the reminder back for the next time it is off."""
    connection.execute(delete(settings).where(settings.c.name == SettingName.OTP_REMINDER.value))


def otp_link(secret: str, username: str, issuer: str) -> str:
    """Return the link an authenticator app reads from the QR code."""
    name, issuer = quote(username, safe=""), quote(issuer, safe="")
    return f"otpauth://totp/{issuer}:{name}?secret={secret}&issuer={issuer}&digits=6&period={OTP_STEP_SECONDS}"
