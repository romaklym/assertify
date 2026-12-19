"""Sealed boxes: encrypt a saved login so only the disposable cloud browsers can open it.

The user's computer seals each login to the browser fleet's public key (X25519). The relay at
mcp.assertify.co stores and forwards the sealed bytes but has no private key, so it can't read them.
Only a disposable browser machine, which gets the private key as a secret of its own app, opens them,
and only in memory, for the one session it runs.

Format: b"AS2" | ephemeral public key (32) | nonce (12) | AES-256-GCM ciphertext.
The AES key is HKDF-SHA256 of the X25519 shared secret, salted with both public keys. The caller's
associated data (the account and slot) is bound in, so a blob can't be moved to another account.
"""

from __future__ import annotations

import hashlib
import secrets

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"AS2"
INFO = b"assertify-sealed-v1"
_RAW = {"encoding": serialization.Encoding.Raw, "format": serialization.PublicFormat.Raw}


class SealError(Exception):
    pass


def keygen() -> tuple[str, str]:
    """A new fleet key pair as (private hex, public hex)."""
    priv = X25519PrivateKey.generate()
    raw = priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    return raw.hex(), priv.public_key().public_bytes(**_RAW).hex()


def public_of(private_hex: str) -> str:
    return _private(private_hex).public_key().public_bytes(**_RAW).hex()


def fingerprint(public_hex: str) -> str:
    """A short, readable fingerprint for pinning and for people to compare."""
    d = hashlib.sha256(bytes.fromhex(public_hex)).hexdigest()[:20].upper()
    return "-".join(d[i : i + 4] for i in range(0, 20, 4))


def _private(private_hex: str) -> X25519PrivateKey:
    try:
        return X25519PrivateKey.from_private_bytes(bytes.fromhex(private_hex.strip()))
    except ValueError as e:
        raise SealError("The fleet private key isn't 32 bytes of hex.") from e


def _public(public_hex: str) -> X25519PublicKey:
    try:
        return X25519PublicKey.from_public_bytes(bytes.fromhex(public_hex.strip()))
    except ValueError as e:
        raise SealError("The fleet public key isn't 32 bytes of hex.") from e


def _key(shared: bytes, eph: bytes, recipient: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=eph + recipient, info=INFO).derive(shared)


def seal(public_hex: str, plaintext: bytes, aad: bytes) -> bytes:
    recipient = _public(public_hex)
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(**_RAW)
    key = _key(eph.exchange(recipient), eph_pub, recipient.public_bytes(**_RAW))
    nonce = secrets.token_bytes(12)
    return MAGIC + eph_pub + nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def open_(private_hex: str, blob: bytes, aad: bytes) -> bytes:
    if not blob.startswith(MAGIC) or len(blob) < 3 + 32 + 12 + 16:
        raise SealError("Not a sealed Assertify login.")
    priv = _private(private_hex)
    eph_pub, nonce, ct = blob[3:35], blob[35:47], blob[47:]
    try:
        shared = priv.exchange(X25519PublicKey.from_public_bytes(eph_pub))
        key = _key(shared, eph_pub, priv.public_key().public_bytes(**_RAW))
        return AESGCM(key).decrypt(nonce, ct, aad)
    except Exception as e:
        raise SealError("Could not open the sealed login (wrong key, wrong account, or tampered).") from e


def aad(account: str, slot: str) -> bytes:
    return f"assertify:{account}:{slot}".encode()
