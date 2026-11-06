import pytest

from menuyield.ondc.signing import (
    KeyId,
    SignatureError,
    generate_keypair,
    load_private_key,
    load_public_key,
    sign,
    verify,
)

NOW = 1_794_000_000
SENDER = KeyId(subscriber_id="buyer.menuyield.in", unique_key_id="k1")
BODY = b'{"context":{"action":"confirm","domain":"ONDC:RET11"},"message":{}}'


@pytest.fixture
def keys():
    pair = generate_keypair()
    return load_private_key(pair["private_key"]), load_public_key(pair["public_key"])


def _lookup(public_key):
    return lambda key_id: public_key if key_id == SENDER else None


def test_round_trip(keys):
    private_key, public_key = keys
    header = sign(BODY, SENDER, private_key, now=NOW)

    assert 'keyId="buyer.menuyield.in|k1|ed25519"' in header
    assert verify(BODY, header, _lookup(public_key), now=NOW + 10) == SENDER


def test_tampered_body_rejected(keys):
    private_key, public_key = keys
    header = sign(BODY, SENDER, private_key, now=NOW)
    with pytest.raises(SignatureError, match="does not match"):
        verify(BODY.replace(b"confirm", b"cancel"), header, _lookup(public_key), now=NOW)


def test_expired_signature_rejected(keys):
    private_key, public_key = keys
    header = sign(BODY, SENDER, private_key, now=NOW, ttl_seconds=60)
    with pytest.raises(SignatureError, match="validity window"):
        verify(BODY, header, _lookup(public_key), now=NOW + 120)


def test_unknown_sender_rejected(keys):
    private_key, _ = keys
    header = sign(BODY, KeyId("stranger.example", "k9"), private_key, now=NOW)
    with pytest.raises(SignatureError, match="no registry key"):
        verify(BODY, header, _lookup(None), now=NOW)


def test_libsodium_64_byte_secret_key_accepted(keys):
    import base64

    pair = generate_keypair()
    sodium_secret = base64.b64encode(
        base64.b64decode(pair["private_key"]) + base64.b64decode(pair["public_key"])
    ).decode()
    header = sign(BODY, SENDER, load_private_key(sodium_secret), now=NOW)
    assert verify(BODY, header, _lookup(load_public_key(pair["public_key"])), now=NOW) == SENDER


@pytest.mark.parametrize("header", [None, "", "Bearer abc", 'Signature keyId="only-one-part"'])
def test_malformed_header_rejected(keys, header):
    _, public_key = keys
    with pytest.raises(SignatureError):
        verify(BODY, header, _lookup(public_key), now=NOW)
