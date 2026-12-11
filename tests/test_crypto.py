"""Tests for token encryption."""
from __future__ import annotations

import base64

import pytest

from custom_components.private_hacs import crypto

from .conftest import MACHINE_ID

SECRET = bytes.fromhex(MACHINE_ID)
TOKEN = "github_pat_example"


def test_round_trip() -> None:
    value = crypto.encrypt_token(SECRET, TOKEN)
    assert TOKEN not in value
    assert crypto.decrypt_token(SECRET, value) == TOKEN


def test_format() -> None:
    version, salt, data = crypto.encrypt_token(SECRET, TOKEN).split(":")
    assert version == "v1"
    assert len(base64.b64decode(salt)) == 16
    assert len(base64.b64decode(data)) == 12 + len(TOKEN) + 16


def test_salt_and_nonce_are_random() -> None:
    first = crypto.encrypt_token(SECRET, TOKEN).split(":")
    second = crypto.encrypt_token(SECRET, TOKEN).split(":")
    assert first[1] != second[1]
    assert first[2] != second[2]


def test_known_value() -> None:
    """Pin the format: stored tokens must stay readable in later versions."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    salt, nonce = b"s" * 16, b"n" * 12
    key = HKDF(
        algorithm=SHA256(), length=32, salt=salt, info=b"private_hacs github token v1"
    ).derive(SECRET)
    sealed = nonce + AESGCM(key).encrypt(nonce, TOKEN.encode(), b"private_hacs")
    value = f"v1:{base64.b64encode(salt).decode()}:{base64.b64encode(sealed).decode()}"
    assert crypto.decrypt_token(SECRET, value) == TOKEN


def test_other_machine() -> None:
    value = crypto.encrypt_token(SECRET, TOKEN)
    with pytest.raises(crypto.TokenDecryptError):
        crypto.decrypt_token(bytes.fromhex("f" * 32), value)


@pytest.mark.parametrize("part", [1, 2])
def test_every_tampered_byte_is_detected(part: int) -> None:
    parts = crypto.encrypt_token(SECRET, TOKEN).split(":")
    raw = base64.b64decode(parts[part])
    for index in range(len(raw)):
        changed = bytearray(raw)
        changed[index] ^= 1
        tampered = list(parts)
        tampered[part] = base64.b64encode(changed).decode()
        with pytest.raises(crypto.TokenDecryptError):
            crypto.decrypt_token(SECRET, ":".join(tampered))


@pytest.mark.parametrize(
    "value",
    [
        "",
        TOKEN,
        "v1",
        "v1::",
        "v1:a:b:c",
        "v1:***:***",
        "v1:c2hvcnQ=:c2hvcnQ=",
        "v1:é:é",
        None,
    ],
)
def test_malformed(value) -> None:
    with pytest.raises(crypto.TokenDecryptError):
        crypto.decrypt_token(SECRET, value)


def test_unknown_version() -> None:
    value = crypto.encrypt_token(SECRET, TOKEN)
    with pytest.raises(crypto.TokenDecryptError):
        crypto.decrypt_token(SECRET, "v2" + value[2:])


@pytest.mark.parametrize("raw", [MACHINE_ID, f"{MACHINE_ID}\n", MACHINE_ID.upper()])
def test_valid_machine_id(raw: str) -> None:
    assert crypto.parse_machine_id(raw) == SECRET


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "\n",
        "uninitialized\n",
        "0" * 32,
        MACHINE_ID[:-1],
        MACHINE_ID + "0",
        "g" * 32,
        f"{MACHINE_ID}\n{MACHINE_ID}",
        "01234567-89ab-cdef-0123-456789abcdef",
    ],
)
def test_invalid_machine_id(raw: str) -> None:
    assert crypto.parse_machine_id(raw) is None


async def test_get_machine_id(hass, haos) -> None:
    assert await crypto.async_get_machine_id(hass) == SECRET


async def test_get_machine_id_without_supervisor(hass) -> None:
    assert await crypto.async_get_machine_id(hass) is None


async def test_get_machine_id_missing_file(hass, haos, machine_id_path) -> None:
    machine_id_path.unlink()
    assert await crypto.async_get_machine_id(hass) is None


async def test_get_machine_id_not_text(hass, haos, machine_id_path) -> None:
    machine_id_path.write_bytes(b"\xff" * 32)
    assert await crypto.async_get_machine_id(hass) is None
