import os
import sys
from base64 import b64decode, b64encode
from hashlib import sha256
from pathlib import Path
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

# Whoever holds the public half can only lock a value. Only the worker has the root key, which opens it.
SUITE: Final = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_256_GCM)
ROOT_KEY_NAME: Final = ".root-key"


class CannotOpen(Exception):
    pass


def make_root_key(folder: Path) -> X25519PrivateKey:
    key = X25519PrivateKey.generate()
    descriptor = os.open(folder / ROOT_KEY_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(b64encode(key.private_bytes_raw()))
        stream.flush()
        os.fsync(stream.fileno())
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return key


def root_key_from(text: bytes) -> X25519PrivateKey:
    try:
        return X25519PrivateKey.from_private_bytes(b64decode(text.strip(), validate=True))
    except ValueError:
        reason = "That isn't a root key of Launchplane."
        raise CannotOpen(reason) from None


def read_root_key(folder: Path) -> X25519PrivateKey:
    try:
        return root_key_from((folder / ROOT_KEY_NAME).read_bytes())
    except OSError:
        reason = "The root key could not be read. Saved keys stay locked until it is back."
        raise CannotOpen(reason) from None


def public_half(key: X25519PrivateKey) -> str:
    return b64encode(key.public_key().public_bytes_raw()).decode()


# Made from the public half, so two copies of the root key can be compared without showing either.
def fingerprint(public: str) -> str:
    return sha256(b64decode(public)).hexdigest()[:16]


def lock(value: bytes, public: str) -> str:
    return b64encode(SUITE.encrypt(value, X25519PublicKey.from_public_bytes(b64decode(public)))).decode()


def unlock(sealed: str, key: X25519PrivateKey) -> bytes:
    try:
        return SUITE.decrypt(b64decode(sealed, validate=True), key)
    except InvalidTag, ValueError:
        reason = "A saved key was locked for another root key, or it is damaged."
        raise CannotOpen(reason) from None


# Prints the fingerprint of the root key it's given, for comparing a copy with the one the worker uses.
if __name__ == "__main__":
    sys.stdout.write(f"{fingerprint(public_half(root_key_from(sys.stdin.buffer.read())))}\n")
