"""Password protection for downloaded backups: scrypt key derivation + AES-256-GCM.

File layout (the whole header is authenticated, so no byte can be changed unnoticed):
``magic(8) | version(1) | log2_n(1) | r(1) | p(1) | salt(16) | nonce(12) | ciphertext+tag``
The password is never stored or logged.
"""

from __future__ import annotations

import os
import struct
import unicodedata

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"LEMONBKP"
FORMAT_VERSION = 1
MAX_PASSWORD_CHARS = 1024
_SCRYPT_LOG2_N = 17
_SCRYPT_R = 8
_SCRYPT_P = 1
_HEADER = struct.Struct(">8sBBBB16s12s")

WRONG_OPEN_MESSAGE = (
    "That password did not open this backup, or the file is damaged. Nothing was changed."
)


class BackupPasswordError(ValueError):
    """The backup is password-protected and the password is missing or does not open it."""


def is_protected_backup(data: bytes) -> bool:
    return data.startswith(MAGIC)


def _derive_key(password: str, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    secret = unicodedata.normalize("NFC", password).encode("utf-8", errors="surrogatepass")
    return Scrypt(salt=salt, length=32, n=1 << log2_n, r=r, p=p).derive(secret)


def protect_backup(plain: bytes, password: str) -> bytes:
    if not password or len(password) > MAX_PASSWORD_CHARS:
        raise ValueError("Choose a backup password between 1 and 1024 characters.")
    salt = os.urandom(16)
    nonce = os.urandom(12)
    header = _HEADER.pack(
        MAGIC, FORMAT_VERSION, _SCRYPT_LOG2_N, _SCRYPT_R, _SCRYPT_P, salt, nonce
    )
    key = _derive_key(password, salt, _SCRYPT_LOG2_N, _SCRYPT_R, _SCRYPT_P)
    return header + AESGCM(key).encrypt(nonce, plain, header)


def open_protected_backup(data: bytes, password: str) -> bytes:
    if not password:
        raise BackupPasswordError(
            "This backup is password-protected. Enter its password to restore it."
        )
    if len(data) <= _HEADER.size or len(password) > MAX_PASSWORD_CHARS:
        raise BackupPasswordError(WRONG_OPEN_MESSAGE)
    header = data[: _HEADER.size]
    _, version, log2_n, r, p, salt, nonce = _HEADER.unpack(header)
    if version > FORMAT_VERSION:
        raise ValueError(
            "This backup was made by a newer Lemon. Update Lemon, then restore it. "
            "Nothing was changed."
        )
    # Bounded so a tampered header can never ask for an enormous amount of memory.
    if version != FORMAT_VERSION or not 14 <= log2_n <= 18 or r != _SCRYPT_R or p != _SCRYPT_P:
        raise BackupPasswordError(WRONG_OPEN_MESSAGE)
    try:
        key = _derive_key(password, salt, log2_n, r, p)
        return AESGCM(key).decrypt(nonce, data[_HEADER.size :], header)
    except InvalidTag as exc:
        raise BackupPasswordError(WRONG_OPEN_MESSAGE) from exc
