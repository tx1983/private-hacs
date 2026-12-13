"""GitHub API client for Private HACS."""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import aiohttp

from .const import GITHUB_API_BASE, USER_AGENT

_LOGGER = logging.getLogger(__name__)


class GitHubError(Exception):
    """Raised on any GitHub API failure."""


class GitHubAuthError(GitHubError):
    """Raised on 401/403 from GitHub."""


class GitHubForbiddenError(GitHubAuthError):
    """Raised on 403 from GitHub: rate limit or no permission."""


class GitHubNotFoundError(GitHubError):
    """Raised on 404 from GitHub."""


class GitHubClient:
    """Thin authenticated wrapper around the GitHub REST API."""

    def __init__(self, session: aiohttp.ClientSession, token: str) -> None:
        self._session = session
        self._token = token

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }

    async def _get_json(self, url: str) -> Any:
        try:
            return await self._request_json(url)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise GitHubError(f"Could not reach GitHub: {err!r}") from err

    async def _request_json(self, url: str) -> Any:
        async with self._session.get(url, headers=self._headers) as resp:
            if resp.status == 403:
                raise GitHubForbiddenError(f"Forbidden (403): {url}")
            if resp.status == 401:
                raise GitHubAuthError(
                    f"Auth failed ({resp.status}) for {url}"
                )
            if resp.status == 404:
                raise GitHubNotFoundError(f"Not found: {url}")
            if resp.status >= 400:
                raise GitHubError(f"GitHub error {resp.status} for {url}")
            return await resp.json()

    async def verify_token(self) -> dict[str, Any]:
        """Confirm the token works and return /user payload."""
        return await self._get_json(f"{GITHUB_API_BASE}/user")

    async def get_repo(self, full_name: str) -> dict[str, Any]:
        return await self._get_json(f"{GITHUB_API_BASE}/repos/{full_name}")

    async def get_latest_release(self, full_name: str) -> dict[str, Any] | None:
        try:
            return await self._get_json(
                f"{GITHUB_API_BASE}/repos/{full_name}/releases/latest"
            )
        except GitHubNotFoundError:
            return None

    async def list_branches(self, full_name: str) -> list[str]:
        """Branch names, the first hundred."""
        data = await self._get_json(
            f"{GITHUB_API_BASE}/repos/{full_name}/branches?per_page=100"
        )
        return [branch["name"] for branch in data if isinstance(branch, dict)]

    async def get_commit_sha(self, full_name: str, ref: str) -> str:
        """Resolve a branch, tag or commit to a full commit SHA."""
        data = await self._get_json(
            f"{GITHUB_API_BASE}/repos/{full_name}/commits/{quote(ref)}"
        )
        return data["sha"]

    async def get_integration_tree(
        self, full_name: str, integration_name: str, sha: str
    ) -> str | None:
        """Return the git tree hash of custom_components/<integration_name>."""
        try:
            items = await self._get_json(
                f"{GITHUB_API_BASE}/repos/{full_name}/contents/custom_components"
                f"?ref={sha}"
            )
        except GitHubNotFoundError:
            return None
        for item in items if isinstance(items, list) else []:
            if item.get("name") == integration_name and item.get("type") == "dir":
                return item.get("sha")
        return None

    async def download_tarball(self, full_name: str, ref: str) -> bytes:
        """Download a gzipped tarball for the given ref."""
        try:
            return await self._request_tarball(full_name, ref)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise GitHubError(f"Could not reach GitHub: {err!r}") from err

    async def _request_tarball(self, full_name: str, ref: str) -> bytes:
        url = f"{GITHUB_API_BASE}/repos/{full_name}/tarball/{ref}"
        async with self._session.get(
            url, headers=self._headers, allow_redirects=True
        ) as resp:
            if resp.status in (401, 403):
                raise GitHubAuthError(f"Auth failed downloading {url}")
            if resp.status == 404:
                raise GitHubNotFoundError(f"Tarball not found: {url}")
            if resp.status >= 400:
                raise GitHubError(f"Tarball download failed: HTTP {resp.status}")
            return await resp.read()
