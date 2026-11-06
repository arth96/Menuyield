"""Beckn/ONDC HTTP signatures: Ed25519 over a BLAKE2b-512 digest of the exact request body.

Header shape:
    Signature keyId="{subscriber_id}|{unique_key_id}|ed25519",algorithm="ed25519",
    created="{unix}",expires="{unix}",headers="(created) (expires) digest",signature="{base64}"
"""

import base64
import hashlib
import re
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

DEFAULT_TTL_SECONDS = 300
CLOCK_SKEW_SECONDS = 30
_PARAM = re.compile(r'(\w+)="([^"]*)"')


class SignatureError(Exception):
    """The Authorization header is missing, malformed, expired, or does not verify."""


@dataclass(frozen=True)
class KeyId:
    subscriber_id: str
    unique_key_id: str


def body_digest(body: bytes) -> str:
    return base64.b64encode(hashlib.blake2b(body, digest_size=64).digest()).decode()


def signing_string(body: bytes, created: int, expires: int) -> str:
    return f"(created): {created}\n(expires): {expires}\ndigest: BLAKE-512={body_digest(body)}"


def load_private_key(encoded: str) -> Ed25519PrivateKey:
    """Accept a base64 32-byte seed or a 64-byte libsodium secret key (seed followed by public key)."""
    raw = base64.b64decode(encoded)
    if len(raw) not in (32, 64):
        raise ValueError("Ed25519 private key must be 32 or 64 bytes")
    return Ed25519PrivateKey.from_private_bytes(raw[:32])


def load_public_key(encoded: str) -> Ed25519PublicKey:
    raw = base64.b64decode(encoded)
    if len(raw) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def generate_keypair() -> Dict[str, str]:
    """New signing keys: keep `private_key` in a secret store; register `public_key` with ONDC."""
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return {
        "private_key": base64.b64encode(private.private_bytes_raw()).decode(),
        "public_key": base64.b64encode(public).decode(),
    }


def sign(
    body: bytes,
    key_id: KeyId,
    private_key: Ed25519PrivateKey,
    now: Optional[int] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> str:
    created = int(time.time()) if now is None else now
    expires = created + ttl_seconds
    signature = private_key.sign(signing_string(body, created, expires).encode())
    return (
        f'Signature keyId="{key_id.subscriber_id}|{key_id.unique_key_id}|ed25519",'
        f'algorithm="ed25519",created="{created}",expires="{expires}",'
        f'headers="(created) (expires) digest",'
        f'signature="{base64.b64encode(signature).decode()}"'
    )


def verify(
    body: bytes,
    header: Optional[str],
    lookup_public_key: Callable[[KeyId], Optional[Ed25519PublicKey]],
    now: Optional[int] = None,
) -> KeyId:
    """Verify an inbound header against the sender's registry key. Returns the sender on success."""
    if not header or not header.startswith("Signature "):
        raise SignatureError("missing Signature authorization header")
    params = dict(_PARAM.findall(header))
    try:
        subscriber_id, unique_key_id, algorithm = params["keyId"].split("|")
        created = int(params["created"])
        expires = int(params["expires"])
        signature = base64.b64decode(params["signature"])
    except (KeyError, ValueError) as exc:
        raise SignatureError("malformed Signature header") from exc
    if algorithm != "ed25519" or params.get("algorithm") != "ed25519":
        raise SignatureError("unsupported signature algorithm")

    current = int(time.time()) if now is None else now
    if created > current + CLOCK_SKEW_SECONDS or expires < current - CLOCK_SKEW_SECONDS:
        raise SignatureError("signature is outside its validity window")

    key_id = KeyId(subscriber_id=subscriber_id, unique_key_id=unique_key_id)
    public_key = lookup_public_key(key_id)
    if public_key is None:
        raise SignatureError(f"no registry key for {subscriber_id}")
    try:
        public_key.verify(signature, signing_string(body, created, expires).encode())
    except InvalidSignature as exc:
        raise SignatureError("signature does not match body") from exc
    return key_id
