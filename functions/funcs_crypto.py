"""Encryption of secrets at rest."""

from cryptography.fernet import Fernet, InvalidToken


class SecretUnreadable(Exception):
    """A stored secret cannot be decrypted."""


class SecretBox:
    """Encrypts and decrypts text with FERNET_KEY."""

    def __init__(self, key: str) -> None:
        self._fernet = Fernet(key)

    def encrypt(self, value: str) -> str:
        """Return the encrypted form of a value."""
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, token: str) -> str:
        """Return the original value."""
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken:
            raise SecretUnreadable("cannot decrypt: saved with a different FERNET_KEY, or damaged") from None
