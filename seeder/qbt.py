"""Minimal standard-library qBittorrent WebUI v2 client for status checks and prune cleanup."""
from __future__ import annotations

import http.cookiejar
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class QbtError(RuntimeError):
    """Raised when qBittorrent WebUI cannot be reached or rejects a request."""


class QbtClient:
    """Thin client over qBittorrent's /api/v2 endpoints (works with v4 and v5)."""

    def __init__(self, base_url: str, username: str = "", password: str = "", timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self._authed = False

    def login(self) -> None:
        if not self.username and not self.password:
            self._authed = True
            return
        body = urllib.parse.urlencode({"username": self.username, "password": self.password}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/v2/auth/login",
            data=body,
            headers={
                "Origin": self.base_url,
                "Referer": self.base_url,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                text = resp.read().decode("utf-8", "replace").strip()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise QbtError(
                    f"qBittorrent login rejected (HTTP {exc.code}); check QBT_USER and QBT_PASS"
                ) from exc
            raise QbtError(f"qBittorrent HTTP {exc.code} on auth/login") from exc
        except urllib.error.URLError as exc:
            raise QbtError(f"cannot reach qBittorrent at {self.base_url}: {exc}") from exc
        # qBittorrent 5.3+ returns HTTP 204 (empty body); earlier versions return HTTP 200 "Ok.".
        if status != 204 and text not in ("Ok.", ""):
            raise QbtError(f"qBittorrent login failed ({text!r}); check QBT_USER and QBT_PASS")
        self._authed = True

    def _request(self, path: str, data: dict[str, str] | None = None, retry_auth: bool = True) -> bytes:
        if not self._authed:
            self.login()
        encoded = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
        headers = {"Origin": self.base_url, "Referer": self.base_url}
        if encoded is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(
            f"{self.base_url}/api/v2/{path.lstrip('/')}",
            data=encoded,
            headers=headers,
            method="POST" if encoded is not None else "GET",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and retry_auth and (self.username or self.password):
                self._authed = False
                self.login()
                return self._request(path, data=data, retry_auth=False)
            raise QbtError(f"qBittorrent HTTP {exc.code} on {path}") from exc
        except urllib.error.URLError as exc:
            raise QbtError(f"cannot reach qBittorrent at {self.base_url}: {exc}") from exc

    def version(self) -> str:
        return self._request("app/version").decode("utf-8", "replace").strip()

    def list_torrents(self) -> list[dict[str, Any]]:
        raw = self._request("torrents/info")
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, list) else []

    def remove_torrents(self, hashes: list[str], *, delete_files: bool = False) -> None:
        cleaned = [h.strip() for h in hashes if h and h.strip()]
        if not cleaned:
            return
        self._request(
            "torrents/delete",
            data={"hashes": "|".join(cleaned), "deleteFiles": "true" if delete_files else "false"},
        )
