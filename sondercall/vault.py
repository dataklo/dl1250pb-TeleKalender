import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"SONDERCALL1"


def protect(data, password, *, decrypt=False):
    if len(password) < 12:
        raise ValueError("Sicherungskennwort zu kurz.")
    header = data[: len(MAGIC) + 28] if decrypt else MAGIC + os.urandom(28)
    if not header.startswith(MAGIC) or len(header) != len(MAGIC) + 28:
        raise ValueError("Unbekanntes Sicherungsformat.")
    key = Scrypt(salt=header[-28:-12], length=32, n=2**16, r=8, p=1).derive(password.encode())
    if not decrypt:
        return header + AESGCM(key).encrypt(header[-12:], data, header)
    try:
        return AESGCM(key).decrypt(header[-12:], data[len(header) :], header)
    except InvalidTag:
        raise ValueError("Kennwort falsch oder Sicherung beschädigt.") from None
