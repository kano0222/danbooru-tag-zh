from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self, cast
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .config import SourceConfig
from .models import SourceInfo

USER_AGENT = "danbooru-tag-zh/0.1"
MAXIMUM_RETRIES = 3
MAXIMUM_RETRY_DELAY_SECONDS = 60
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class BinaryReader(Protocol):
    def read(self, size: int = -1) -> bytes: ...


class BinaryWriter(Protocol):
    def write(self, data: bytes) -> int: ...


class HttpResponse(BinaryReader, Protocol):
    headers: Message

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


def _request[T](
    url: str,
    timeout: float,
    read: Callable[[HttpResponse], T],
    *,
    headers: dict[str, str] | None = None,
) -> T:
    for attempt in range(MAXIMUM_RETRIES + 1):
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})  # noqa: S310
            response = urlopen(request, timeout=timeout)  # noqa: S310
            with cast(HttpResponse, response) as stream:
                return read(stream)
        except HTTPError as exc:
            exc.close()
            if exc.code not in RETRYABLE_STATUS_CODES or attempt == MAXIMUM_RETRIES:
                raise RuntimeError(f"failed to download {url}: {exc}") from exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            delay = float(retry_after) if retry_after and retry_after.isdecimal() else 2**attempt
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as exc:
            if attempt == MAXIMUM_RETRIES:
                raise RuntimeError(f"failed to download {url}: {exc}") from exc
            delay = 2**attempt
        time.sleep(min(delay, MAXIMUM_RETRY_DELAY_SECONDS))
    raise AssertionError("retry loop terminated unexpectedly")


def resolve_commit(config: SourceConfig) -> str:
    repository = quote(config.repository, safe="/")
    branch = quote(config.branch, safe="")
    url = f"https://api.github.com/repos/{repository}/commits/{branch}"
    token = os.environ.get("GITHUB_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    payload = _request(url, config.timeout_seconds, json.load, headers=headers)
    commit = payload.get("sha") if isinstance(payload, dict) else None
    if not isinstance(commit, str) or len(commit) != 40:
        raise RuntimeError("GitHub returned an invalid commit SHA")
    return commit


def raw_url(config: SourceConfig, commit: str) -> str:
    repository = quote(config.repository, safe="/")
    path = quote(config.database_path, safe="/")
    return f"https://raw.githubusercontent.com/{repository}/{commit}/{path}"


def _copy_limited(source: BinaryReader, destination: BinaryWriter, maximum_bytes: int) -> int:
    total = 0
    while chunk := source.read(1024 * 1024):
        total += len(chunk)
        if total > maximum_bytes:
            raise RuntimeError("upstream SQLite file exceeds the configured size limit")
        destination.write(chunk)
    return total


def acquire_database(
    root: Path,
    config: SourceConfig,
    *,
    commit: str | None = None,
    source: Path | None = None,
) -> tuple[Path, SourceInfo]:
    retrieved_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    if source is not None:
        path = source.resolve()
        if not path.is_file():
            raise ValueError(f"SQLite source does not exist: {path}")
        size = path.stat().st_size
        if size > config.maximum_download_bytes:
            raise ValueError("local SQLite file exceeds the configured size limit")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        info = SourceInfo(
            repository=config.repository,
            branch=config.branch,
            commit="local",
            download_url=path.as_uri(),
            retrieved_at=retrieved_at,
            sqlite_sha256=digest,
            sqlite_size=size,
        )
        return path, info

    resolved = commit or resolve_commit(config)
    if len(resolved) != 40 or any(char not in "0123456789abcdefABCDEF" for char in resolved):
        raise ValueError("commit must be a 40-character hexadecimal SHA")
    resolved = resolved.lower()
    url = raw_url(config, resolved)
    cache = root / ".cache/upstream" / resolved / "tag.sqlite"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache.parent) as directory:
            temporary = Path(directory) / "tag.sqlite"

            def save(response: HttpResponse) -> None:
                length = response.headers.get("Content-Length")
                expected = int(length) if length else None
                if expected is not None and expected > config.maximum_download_bytes:
                    raise RuntimeError("upstream SQLite file exceeds the configured size limit")
                with temporary.open("wb") as handle:
                    size = _copy_limited(response, handle, config.maximum_download_bytes)
                if expected is not None and size < expected:
                    raise ConnectionError(
                        f"incomplete download: received {size} of {expected} bytes"
                    )

            _request(url, config.timeout_seconds, save)
            temporary.replace(cache)
    size = cache.stat().st_size
    digest = hashlib.sha256(cache.read_bytes()).hexdigest()
    info = SourceInfo(
        repository=config.repository,
        branch=config.branch,
        commit=resolved,
        download_url=url,
        retrieved_at=retrieved_at,
        sqlite_sha256=digest,
        sqlite_size=size,
    )
    return cache, info
