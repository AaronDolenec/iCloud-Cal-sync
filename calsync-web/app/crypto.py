"""Verschlüsselung gespeicherter Passwörter und Passwort-Hashing."""
import base64
import hashlib
import hmac
import os
from typing import Optional

from cryptography.fernet import Fernet

from . import settings

_fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(("calsync:" + settings.SECRET_KEY).encode()).digest()))


def encrypt(plain: str) -> str:
    return _fernet.encrypt(plain.encode()).decode()


def decrypt(token: str) -> str:
    return _fernet.decrypt(token.encode()).decode()


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 300_000)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def verify_password(pw: str, stored: Optional[str]) -> bool:
    if not stored or not stored.startswith("pbkdf2$"):
        return False
    _, salt, dk = stored.split("$")
    test = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 300_000)
    return hmac.compare_digest(test.hex(), dk)
