"""Encryption of the GitHub token with a key bound to this machine.

The key is derived from the host's machine-id every time it is needed and is
never stored. Copies of /config and Home Assistant backups do not contain the
machine-id, so the token cannot be recovered from them alone. Code running on
this machine can still read the machine-id: this is not protection against it.
"""
from __future__ import annotations

import base64
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from homeassistant.core import HomeAssistant
from homeassistant.helpers.hassio import is_hassio

from .const import CONF_GITHUB_TOKEN, CONF_GITHUB_TOKEN_ENCRYPTED

MACHINE_ID_PATH = Path("/etc/machine-id")

_FORMAT = "v1"
_HKDF_INFO = b"private_hacs github token v1"
_AAD = b"private_hacs"
_KEY_LEN = 32
_SALT_LEN = 16
_NONCE_LEN = 12
_TAG_LEN = 16

_MACHINE_ID_RE = re.compile(r"[0-9a-fA-F]{32}")


class TokenDecryptError(Exception):
    """The stored token cannot be decrypted on this machine."""


def parse_machine_id(raw: str) -> bytes | None:
    """Return the machine-id as bytes, or None if it is not usable."""
    value = raw.strip()
    if not _MACHINE_ID_RE.fullmatch(value):
        return None
    machine_id = bytes.fromhex(value)
    return machine_id if any(machine_id) else None


def _read_machine_id() -> bytes | None:
    try:
        return parse_machine_id(MACHINE_ID_PATH.read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError):
        return None


async def async_get_machine_id(hass: HomeAssistant) -> bytes | None:
    """Return this machine's id, or None if the token must not be encrypted.

    Only Supervisor mounts the host's machine-id into the Core container. In a
    plain container the file is part of the image, so every installation has
    the same value and it must not be used as a secret.
    """
    if not is_hassio(hass):
        return None
    return await hass.async_add_executor_job(_read_machine_id)


def _derive_key(machine_id: bytes, salt: bytes) -> bytes:
    return HKDF(
        algorithm=SHA256(), length=_KEY_LEN, salt=salt, info=_HKDF_INFO
    ).derive(machine_id)


def encrypt_token(machine_id: bytes, token: str) -> str:
    """Encrypt to 'v1:<b64 salt>:<b64 nonce+ciphertext>'."""
    salt = os.urandom(_SALT_LEN)
    nonce = os.urandom(_NONCE_LEN)
    ciphertext = AESGCM(_derive_key(machine_id, salt)).encrypt(
        nonce, token.encode(), _AAD
    )
    return ":".join(
        (
            _FORMAT,
            base64.b64encode(salt).decode(),
            base64.b64encode(nonce + ciphertext).decode(),
        )
    )


def decrypt_token(machine_id: bytes, value: str) -> str:
    """Reverse encrypt_token; raise TokenDecryptError on any failure."""
    try:
        version, salt_b64, data_b64 = value.split(":")
        salt = base64.b64decode(salt_b64, validate=True)
        data = base64.b64decode(data_b64, validate=True)
    except (AttributeError, ValueError) as err:
        raise TokenDecryptError("Malformed encrypted token") from err
    if (
        version != _FORMAT
        or len(salt) != _SALT_LEN
        or len(data) < _NONCE_LEN + _TAG_LEN
    ):
        raise TokenDecryptError("Malformed encrypted token")

    try:
        return (
            AESGCM(_derive_key(machine_id, salt))
            .decrypt(data[:_NONCE_LEN], data[_NONCE_LEN:], _AAD)
            .decode()
        )
    except (InvalidTag, UnicodeDecodeError) as err:
        raise TokenDecryptError(
            "Token was encrypted on another machine or is corrupted"
        ) from err


async def async_data_with_token(
    hass: HomeAssistant, token: str, data: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Return config entry data holding the token in exactly one form."""
    new_data = {
        key: value
        for key, value in (data or {}).items()
        if key not in (CONF_GITHUB_TOKEN, CONF_GITHUB_TOKEN_ENCRYPTED)
    }
    machine_id = await async_get_machine_id(hass)
    if machine_id is None:
        new_data[CONF_GITHUB_TOKEN] = token
    else:
        new_data[CONF_GITHUB_TOKEN_ENCRYPTED] = encrypt_token(machine_id, token)
    return new_data


async def async_read_token(hass: HomeAssistant, data: Mapping[str, Any]) -> str:
    """Return the token from data written by async_data_with_token."""
    encrypted: str | None = data.get(CONF_GITHUB_TOKEN_ENCRYPTED)
    if encrypted is not None:
        machine_id = await async_get_machine_id(hass)
        if machine_id is None:
            raise TokenDecryptError(
                "The machine-id needed to decrypt the GitHub token is unavailable"
            )
        return decrypt_token(machine_id, encrypted)

    plaintext: str | None = data.get(CONF_GITHUB_TOKEN)
    if not plaintext:
        raise TokenDecryptError("No GitHub token is stored")
    return plaintext


async def async_encrypt_data(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> dict[str, Any]:
    """Return data with a plaintext token encrypted, where possible."""
    if CONF_GITHUB_TOKEN in data:
        return await async_data_with_token(hass, data[CONF_GITHUB_TOKEN], data)
    return dict(data)
