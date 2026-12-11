"""Minimal Jiten API client. Uses only the standard library so the add-on has no dependencies.

The add-on only ever calls these endpoints, all of which accept an API key:

- ``GET /api/auth/me`` to check the key,
- ``POST /api/user/vocabulary/resolve-words`` to learn which Jiten word a note lands on,
- ``POST /api/user/vocabulary/import-from-anki`` to send cards, the same endpoint as the site's
  AnkiConnect import,
- ``GET /api/user/vocabulary/cards``, read-only, for the preview before a first sync,
- ``GET /api/user/vocabulary/export``, read-only, when the user downloads a backup.

The key only ever goes to the configured address over HTTPS (plain HTTP is allowed for a Jiten
running on this computer), and redirects are never followed, so it can't be forwarded elsewhere.
"""

from __future__ import annotations

import gzip
import http.client
import json
import ssl
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import __version__

ME_PATH = "/api/auth/me"
IMPORT_PATH = "/api/user/vocabulary/import-from-anki"
RESOLVE_PATH = "/api/user/vocabulary/resolve-words"
CARDS_PATH = "/api/user/vocabulary/cards"
EXPORT_PATH = "/api/user/vocabulary/export?includeWordText=true"
RESOLVE_BATCH = 2000  # server maximum per request
RESOLVE_BATCH_PARSED = 500  # server maximum when parsing words
GZIP_MIN_BYTES = 1024  # only compress import bodies large enough to benefit from gzip


class JitenError(Exception):
    """A failed call. ``kind`` is one of: auth, rate_limited, bad_request, server, network, config."""

    def __init__(self, kind: str, message: str, status: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def address_problem(base_url: str) -> str | None:
    """Why the server URL can't be used, or None. The key must not travel unencrypted."""
    if any(ord(ch) <= 32 or ord(ch) > 126 for ch in base_url):
        return "The server URL isn't a valid URL."
    try:
        parts = urlsplit(base_url)
        host = (parts.hostname or "").lower()
        _ = parts.port
    except ValueError:
        return "The server URL isn't a valid URL."
    if not host or parts.query or parts.fragment or parts.username or parts.password:
        return "The server URL isn't a valid URL."
    if parts.scheme == "https" or (parts.scheme == "http" and host in LOCAL_HOSTS):
        return None
    return "The server URL must start with https:// (plain http is only allowed for localhost)."


def _key_problem(api_key: str) -> str | None:
    if any(ord(ch) <= 32 or ord(ch) > 126 for ch in api_key):
        return "The API key contains invalid characters. Copy it again from jiten.moe → Settings."
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, N802
        return None  # urllib then raises the 3xx as an HTTPError


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # Bundled Pythons on macOS/Windows can have an empty OpenSSL CA store, so add certifi when present.
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    return ctx


_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_ssl_context()))


@dataclass
class JitenUser:
    id: str
    username: str


class JitenClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 120.0, min_interval: float = 0.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout
        # Minimum gap between two requests from this client, so a large first sync is spread out
        # instead of arriving back to back.
        self.min_interval = min_interval
        self._last_request = 0.0

    def me(self) -> JitenUser:
        if not self.api_key:
            raise JitenError("auth", "No Jiten API key set.")
        data = self._request("GET", ME_PATH, timeout=15)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected response.")
        return JitenUser(id=str(data.get("id") or ""), username=str(data.get("userName") or ""))

    def import_cards(
        self,
        entries: list[dict],
        parse_words: bool,
        *,
        batch_id: str | None = None,
        deck_name: str | None = None,
    ) -> dict:
        body: dict = {"cards": entries, "overwrite": True, "parseWords": parse_words}
        if batch_id:
            body["batchId"] = batch_id
        if deck_name:
            body["deckName"] = deck_name
        data = self._request("POST", IMPORT_PATH, body=body, compress=True)
        if not isinstance(data, dict):
            raise JitenError("server", "Jiten sent an unexpected response.")
        return data

    def cards(self) -> list[dict]:
        """Every card on the account, as the site's vocabulary page lists them."""
        data = self._request("GET", CARDS_PATH, timeout=300)
        return data if isinstance(data, list) else []

    def export(self) -> bytes:
        """A full backup of the account's cards and review history, the same file as the site's
        "Export Complete Vocabulary" button. Restore it from Settings › Vocabulary on Jiten."""
        if not self.api_key:
            raise JitenError("auth", "No Jiten API key set.")
        raw = self._request("GET", EXPORT_PATH, timeout=600, as_bytes=True)
        if not raw:
            raise JitenError("server", "Jiten returned an empty backup file.")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise JitenError("server", "Jiten returned an invalid backup file.") from None
        if not isinstance(parsed, (dict, list)):
            raise JitenError("server", "Jiten returned an invalid backup file.")
        return raw

    def resolve_words(self, pairs: list[tuple[str, str]], parse_words: bool) -> dict[tuple[str, str], tuple[int, int] | None]:
        """Which Jiten word each (word, reading) lands on, using the same matching as the import.
        Pairs with no match map to None."""
        batch = RESOLVE_BATCH_PARSED if parse_words else RESOLVE_BATCH
        result: dict[tuple[str, str], tuple[int, int] | None] = {pair: None for pair in pairs}
        for i in range(0, len(pairs), batch):
            body = {"pairs": [{"word": w, "reading": r} for w, r in pairs[i:i + batch]], "parseWords": parse_words}
            data = self._request("POST", RESOLVE_PATH, body=body)
            if not isinstance(data, dict):
                raise JitenError("server", "Jiten sent an unexpected response.")
            for hit in data.get("resolved") or []:
                pair = (str(hit.get("word") or ""), str(hit.get("reading") or ""))
                if pair in result:
                    result[pair] = (int(hit["wordId"]), int(hit["readingIndex"]))
        return result

    def _request(self, method: str, path: str, body: dict | None = None, timeout: float | None = None,
                 as_bytes: bool = False, compress: bool = False):
        problem = address_problem(self.base_url)
        if problem:
            raise JitenError("config", problem)
        key_err = _key_problem(self.api_key)
        if key_err:
            raise JitenError("auth", key_err)
        if self.min_interval:
            wait = self._last_request + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
        data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8") if body is not None else None
        headers = {
            "X-Api-Key": self.api_key,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": f"JitenSync/{__version__}",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
            if compress and len(data) >= GZIP_MIN_BYTES:
                data = gzip.compress(data)
                headers["Content-Encoding"] = "gzip"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with _OPENER.open(req, timeout=timeout or self.timeout) as resp:
                raw = _read_body(resp)
        except urllib.error.HTTPError as e:
            raise _http_error(e) from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, EOFError, zlib.error) as e:
            reason = getattr(e, "reason", e)
            raise JitenError("network", f"Couldn't reach Jiten: {reason}") from None
        if as_bytes:
            return raw
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise JitenError("server", "Jiten sent a response that isn't JSON.") from None


def _read_body(resp) -> bytes:
    raw = resp.read()
    encoding = (resp.headers.get("Content-Encoding") or "").lower() if resp.headers else ""
    if encoding == "gzip" and raw:
        return gzip.decompress(raw)
    return raw


def _http_error(e: urllib.error.HTTPError) -> JitenError:
    try:
        detail = _read_body(e).decode("utf-8", "replace").strip()
    except Exception:
        detail = ""
    finally:
        e.close()
    detail = _short(detail)
    status = e.code
    if 300 <= status < 400:
        return JitenError("config", f"Jiten redirected the request ({status}). Check the Custom server URL in the "
                                    "add-on settings. The key isn't sent to redirect targets.", status)
    if status in (401, 403):
        return JitenError("auth", "Jiten rejected the API key. Check it in the add-on settings.", status)
    if status == 429:
        retry_after = None
        header = e.headers.get("Retry-After") if e.headers else None
        if header and header.strip().isdigit():
            retry_after = min(int(header.strip()), 24 * 3600)
        return JitenError("rate_limited", "Jiten is rate-limiting requests. Will try again on the next sync.",
                          status, retry_after)
    if 400 <= status < 500:
        return JitenError("bad_request", f"Jiten refused the request ({status}): {detail or e.reason}", status)
    return JitenError("server", f"Jiten had a server error ({status}). Will try again on the next sync.", status)


def _short(text: str, limit: int = 300) -> str:
    # ASP.NET problem responses are JSON, so extract the human-readable message when present.
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            text = str(parsed.get("detail") or parsed.get("title") or text)
        elif isinstance(parsed, str):
            text = parsed
    except ValueError:
        pass
    return text if len(text) <= limit else text[:limit] + "…"
