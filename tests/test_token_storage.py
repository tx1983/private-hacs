"""Tests for how the token is kept in the config entry."""
from __future__ import annotations

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.private_hacs.config_flow import TOKEN_URL
from custom_components.private_hacs.const import (
    CONF_GITHUB_TOKEN,
    CONF_GITHUB_TOKEN_ENCRYPTED,
    DOMAIN,
    ISSUE_TOKEN_UNENCRYPTED,
)
from custom_components.private_hacs.crypto import decrypt_token, encrypt_token
from custom_components.private_hacs.github import GitHubAuthError, GitHubError

from .conftest import MACHINE_ID

SECRET = bytes.fromhex(MACHINE_ID)
OTHER_MACHINE_ID = "f" * 32
OTHER_SECRET = bytes.fromhex(OTHER_MACHINE_ID)
TOKEN = "github_pat_old"
NEW_TOKEN = "github_pat_new"


def add_entry(hass, data: dict) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data=data)
    entry.add_to_hass(hass)
    return entry


async def setup(hass, entry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def assert_encrypted(entry, token: str, secret: bytes = SECRET) -> None:
    assert set(entry.data) == {CONF_GITHUB_TOKEN_ENCRYPTED}
    assert decrypt_token(secret, entry.data[CONF_GITHUB_TOKEN_ENCRYPTED]) == token


def assert_plaintext(entry, token: str) -> None:
    assert dict(entry.data) == {CONF_GITHUB_TOKEN: token}


def get_issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_TOKEN_UNENCRYPTED)


def reauth_flows(hass) -> list:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


def assert_token_link(form) -> None:
    assert form["type"] is FlowResultType.FORM
    assert form["description_placeholders"]["token_url"] == TOKEN_URL


# --- Initial setup ----------------------------------------------------------


async def run_user_flow(hass):
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert_token_link(form)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {CONF_GITHUB_TOKEN: f" {TOKEN} "}
    )
    await hass.async_block_till_done()
    return result


async def test_user_flow_on_haos(hass, haos, verify_token) -> None:
    result = await run_user_flow(hass)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert_encrypted(entry, TOKEN)
    assert get_issue(hass) is None
    # Once in the flow, once in setup with the decrypted token.
    assert verify_token.seen == [TOKEN, TOKEN]


async def test_user_flow_without_supervisor(hass) -> None:
    result = await run_user_flow(hass)

    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert_plaintext(entry, TOKEN)
    issue = get_issue(hass)
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == ISSUE_TOKEN_UNENCRYPTED
    assert not issue.is_fixable


async def test_user_flow_on_haos_with_bad_machine_id(
    hass, haos, machine_id_path
) -> None:
    machine_id_path.write_text("uninitialized\n")
    result = await run_user_flow(hass)

    assert_plaintext(result["result"], TOKEN)
    assert get_issue(hass) is not None


@pytest.mark.parametrize(
    ("error", "key"),
    [(GitHubAuthError("x"), "invalid_auth"), (GitHubError("x"), "cannot_connect")],
)
async def test_user_flow_errors(hass, haos, verify_token, error, key) -> None:
    verify_token.side_effect = error
    result = await run_user_flow(hass)
    assert_token_link(result)
    assert result["errors"] == {"base": key}
    assert not hass.config_entries.async_entries(DOMAIN)


# --- Migration of a plaintext token -----------------------------------------


async def test_plaintext_is_encrypted_on_setup(hass, haos, verify_token) -> None:
    entry = add_entry(hass, {CONF_GITHUB_TOKEN: TOKEN})
    await setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert_encrypted(entry, TOKEN)
    assert verify_token.seen == [TOKEN]


async def test_migration_keeps_other_data(hass, haos) -> None:
    entry = add_entry(hass, {CONF_GITHUB_TOKEN: TOKEN, "other": 1})
    await setup(hass, entry)
    assert set(entry.data) == {CONF_GITHUB_TOKEN_ENCRYPTED, "other"}


async def test_encrypted_is_not_rewritten(hass, haos) -> None:
    value = encrypt_token(SECRET, TOKEN)
    entry = add_entry(hass, {CONF_GITHUB_TOKEN_ENCRYPTED: value})
    await setup(hass, entry)
    assert dict(entry.data) == {CONF_GITHUB_TOKEN_ENCRYPTED: value}


async def test_plaintext_without_supervisor(hass) -> None:
    entry = add_entry(hass, {CONF_GITHUB_TOKEN: TOKEN})
    await setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert_plaintext(entry, TOKEN)
    assert get_issue(hass) is not None


async def test_issue_goes_away_once_encrypted(hass) -> None:
    entry = add_entry(hass, {CONF_GITHUB_TOKEN: TOKEN})
    await setup(hass, entry)
    assert get_issue(hass) is not None

    hass.config.components.add("hassio")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert_encrypted(entry, TOKEN)
    assert get_issue(hass) is None


async def test_issue_goes_away_with_the_entry(hass) -> None:
    entry = add_entry(hass, {CONF_GITHUB_TOKEN: TOKEN})
    await setup(hass, entry)
    await hass.config_entries.async_remove(entry.entry_id)
    assert get_issue(hass) is None


# --- Token cannot be decrypted ----------------------------------------------


async def test_machine_change_reauth_and_recovery(
    hass, haos, machine_id_path, verify_token
) -> None:
    entry = add_entry(
        hass, {CONF_GITHUB_TOKEN_ENCRYPTED: encrypt_token(SECRET, TOKEN)}
    )
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED

    machine_id_path.write_text(OTHER_MACHINE_ID)
    verify_token.seen.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert verify_token.seen == []
    [flow] = reauth_flows(hass)

    form = await hass.config_entries.flow.async_configure(flow["flow_id"])
    assert form["step_id"] == "reauth_confirm"
    assert_token_link(form)

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_GITHUB_TOKEN: NEW_TOKEN}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert_encrypted(entry, NEW_TOKEN, OTHER_SECRET)
    assert verify_token.seen == [NEW_TOKEN, NEW_TOKEN]
    assert not reauth_flows(hass)


async def test_move_to_installation_without_supervisor(hass) -> None:
    entry = add_entry(
        hass, {CONF_GITHUB_TOKEN_ENCRYPTED: encrypt_token(SECRET, TOKEN)}
    )
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    [flow] = reauth_flows(hass)

    await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_GITHUB_TOKEN: NEW_TOKEN}
    )
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert_plaintext(entry, NEW_TOKEN)
    assert get_issue(hass) is not None


@pytest.mark.parametrize(
    "data", [{CONF_GITHUB_TOKEN_ENCRYPTED: "v1:broken"}, {CONF_GITHUB_TOKEN: ""}, {}]
)
async def test_unusable_data_asks_for_token(hass, haos, data) -> None:
    entry = add_entry(hass, data)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1


async def test_rejected_token_asks_for_token(hass, haos, verify_token) -> None:
    verify_token.side_effect = GitHubAuthError("x")
    entry = add_entry(
        hass, {CONF_GITHUB_TOKEN_ENCRYPTED: encrypt_token(SECRET, TOKEN)}
    )
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1


# --- Token change through options -------------------------------------------


async def open_update_token(hass, entry):
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    form = await hass.config_entries.options.async_configure(
        menu["flow_id"], {"next_step_id": "update_token"}
    )
    assert_token_link(form)
    return form


async def test_update_token_on_haos(hass, haos, verify_token) -> None:
    entry = add_entry(
        hass, {CONF_GITHUB_TOKEN_ENCRYPTED: encrypt_token(SECRET, TOKEN)}
    )
    await setup(hass, entry)
    form = await open_update_token(hass, entry)

    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {CONF_GITHUB_TOKEN: NEW_TOKEN}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.state is ConfigEntryState.LOADED
    assert_encrypted(entry, NEW_TOKEN)
    assert verify_token.seen == [TOKEN, NEW_TOKEN, NEW_TOKEN]
    assert hass.data[DOMAIN][entry.entry_id]["client"]._token == NEW_TOKEN


async def test_update_token_without_supervisor(hass) -> None:
    entry = add_entry(hass, {CONF_GITHUB_TOKEN: TOKEN})
    await setup(hass, entry)
    form = await open_update_token(hass, entry)

    await hass.config_entries.options.async_configure(
        form["flow_id"], {CONF_GITHUB_TOKEN: NEW_TOKEN}
    )
    await hass.async_block_till_done()
    assert_plaintext(entry, NEW_TOKEN)


async def test_update_token_rejected(hass, haos, verify_token) -> None:
    entry = add_entry(
        hass, {CONF_GITHUB_TOKEN_ENCRYPTED: encrypt_token(SECRET, TOKEN)}
    )
    await setup(hass, entry)
    form = await open_update_token(hass, entry)

    verify_token.side_effect = GitHubAuthError("x")
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {CONF_GITHUB_TOKEN: NEW_TOKEN}
    )
    assert_token_link(result)
    assert result["errors"] == {"base": "invalid_auth"}
    assert_encrypted(entry, TOKEN)
