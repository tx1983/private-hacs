"""Shared fixtures."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

MACHINE_ID = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from this repository."""


@pytest.fixture(autouse=True)
def machine_id_path(tmp_path: Path):
    """Replace /etc/machine-id with a file the test controls."""
    path = tmp_path / "machine-id"
    path.write_text(f"{MACHINE_ID}\n")
    with patch("custom_components.private_hacs.crypto.MACHINE_ID_PATH", path):
        yield path


@pytest.fixture
def haos(hass) -> None:
    """Pretend to run on Home Assistant OS."""
    hass.config.components.add("hassio")


@pytest.fixture(autouse=True)
def verify_token():
    """Make GitHub accept any token; records the token of every client."""
    github = SimpleNamespace(seen=[], side_effect=None)

    async def _verify(self) -> dict[str, str]:
        github.seen.append(self._token)
        if github.side_effect is not None:
            raise github.side_effect
        return {"login": "octocat"}

    with patch(
        "custom_components.private_hacs.github.GitHubClient.verify_token", _verify
    ):
        yield github
