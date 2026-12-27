from __future__ import annotations

import hashlib
import io
import json
from email.message import Message
from http.client import IncompleteRead
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from danbooru_tag_zh import downloader
from danbooru_tag_zh.config import SourceConfig
from danbooru_tag_zh.downloader import acquire_database, raw_url, resolve_commit

from .helpers import make_database


def config(maximum_download_bytes=1024 * 1024) -> SourceConfig:
    return SourceConfig(
        "owner/repo",
        "main",
        "tag.sqlite",
        "data/sources/ffdkj.lock.json",
        10,
        maximum_download_bytes,
    )


def test_raw_url_is_pinned_to_commit():
    assert raw_url(config(), "a" * 40) == (
        "https://raw.githubusercontent.com/owner/repo/" + "a" * 40 + "/tag.sqlite"
    )


@pytest.mark.parametrize("token", [None, "", "test-token"])
def test_commit_query_uses_optional_github_token(monkeypatch, token):
    if token is None:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GITHUB_TOKEN", token)

    def urlopen(request, *, timeout):
        assert request.full_url == "https://api.github.com/repos/owner/repo/commits/main"
        assert request.get_header("User-agent") == downloader.USER_AGENT
        assert request.get_header("Authorization") == (f"Bearer {token}" if token else None)
        assert timeout == config().timeout_seconds
        return io.BytesIO(json.dumps({"sha": "a" * 40}).encode())

    monkeypatch.setattr(downloader, "urlopen", urlopen)
    assert resolve_commit(config()) == "a" * 40


def test_database_download_does_not_send_github_token(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    data = make_database(tmp_path / "tag.sqlite", [("tag", 0, "翻译", 1)]).read_bytes()

    def urlopen(request, *, timeout):
        assert request.full_url == raw_url(config(), "a" * 40)
        assert request.get_header("Authorization") is None
        response = io.BytesIO(data)
        response.headers = Message()
        return response

    monkeypatch.setattr(downloader, "urlopen", urlopen)
    actual, info = acquire_database(tmp_path, config(), commit="a" * 40)
    assert actual.read_bytes() == data
    assert info.commit == "a" * 40


@pytest.mark.parametrize(
    ("retry_after", "expected_delay"), [(None, 1), ("invalid", 1), ("7", 7), ("86400", 60)]
)
def test_database_download_retries_temporary_http_error(
    tmp_path, monkeypatch, retry_after, expected_delay
):
    data = make_database(tmp_path / "tag.sqlite", [("tag", 0, "翻译", 1)]).read_bytes()
    attempts = 0
    delays = []

    def urlopen(request, *, timeout):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            headers = Message()
            if retry_after is not None:
                headers["Retry-After"] = retry_after
            raise HTTPError(request.full_url, 503, "Service Unavailable", headers, io.BytesIO())
        response = io.BytesIO(data)
        response.headers = Message()
        return response

    monkeypatch.setattr(downloader, "urlopen", urlopen)
    monkeypatch.setattr(downloader.time, "sleep", delays.append)

    actual, _ = acquire_database(tmp_path, config(), commit="a" * 40)

    assert actual.read_bytes() == data
    assert attempts == 2
    assert delays == [expected_delay]


def interrupted_response(error):
    response = io.BytesIO()
    response.headers = Message()
    response.headers["Content-Length"] = "100"
    response.read = Mock(side_effect=[b"partial", error])
    return response


@pytest.mark.parametrize(
    "error", [TimeoutError(), ConnectionResetError(), IncompleteRead(b""), b""]
)
def test_restarts_interrupted_download_from_scratch(tmp_path, monkeypatch, error):
    first = interrupted_response(error)
    data = make_database(tmp_path / "tag.sqlite", []).read_bytes()
    second = io.BytesIO(data)
    second.headers = Message()
    second.headers["Content-Length"] = str(len(data))
    opener = Mock(side_effect=[first, second])
    delays = []
    monkeypatch.setattr(downloader, "urlopen", opener)
    monkeypatch.setattr(downloader.time, "sleep", delays.append)

    actual, info = acquire_database(tmp_path, config(), commit="a" * 40)

    assert first.closed and second.closed
    assert delays == [1]
    assert actual.read_bytes() == data
    assert info.sqlite_sha256 == hashlib.sha256(data).hexdigest()
    assert list(actual.parent.iterdir()) == [actual]


def test_open_and_read_failures_share_retry_limit(tmp_path, monkeypatch):
    opener = Mock(
        side_effect=[TimeoutError()]
        + [interrupted_response(TimeoutError("read timed out")) for _ in range(3)]
    )
    delays = []
    monkeypatch.setattr(downloader, "urlopen", opener)
    monkeypatch.setattr(downloader.time, "sleep", delays.append)

    with pytest.raises(RuntimeError, match="read timed out"):
        acquire_database(tmp_path, config(), commit="a" * 40)

    assert opener.call_count == 4
    assert delays == [1, 2, 4]
    assert not list((tmp_path / ".cache/upstream" / ("a" * 40)).iterdir())


def test_commit_query_retries_read_timeout(monkeypatch):
    first = io.BytesIO()
    first.read = Mock(side_effect=TimeoutError())
    second = io.BytesIO(json.dumps({"sha": "b" * 40}).encode())
    monkeypatch.setattr(downloader, "urlopen", Mock(side_effect=[first, second]))
    delays = []
    monkeypatch.setattr(downloader.time, "sleep", delays.append)

    assert resolve_commit(config()) == "b" * 40
    assert delays == [1]
    assert first.closed and second.closed


@pytest.mark.parametrize("with_length", [True, False])
def test_oversized_download_fails_without_retry_or_cache(tmp_path, monkeypatch, with_length):
    response = io.BytesIO(b"1234")
    response.headers = Message()
    if with_length:
        response.headers["Content-Length"] = "4"
    monkeypatch.setattr(downloader, "urlopen", Mock(return_value=response))
    monkeypatch.setattr(downloader.time, "sleep", lambda _: pytest.fail("unexpected retry"))

    with pytest.raises(RuntimeError, match="size limit"):
        acquire_database(tmp_path, config(maximum_download_bytes=3), commit="a" * 40)

    assert response.closed
    assert not list((tmp_path / ".cache/upstream" / ("a" * 40)).iterdir())


def test_request_does_not_retry_permanent_http_error(monkeypatch):
    attempts = 0

    def urlopen(request, *, timeout):
        nonlocal attempts
        attempts += 1
        raise HTTPError(request.full_url, 404, "Not Found", Message(), io.BytesIO())

    monkeypatch.setattr(downloader, "urlopen", urlopen)
    monkeypatch.setattr(downloader.time, "sleep", lambda _: pytest.fail("unexpected retry"))

    with pytest.raises(RuntimeError, match="HTTP Error 404"):
        resolve_commit(config())

    assert attempts == 1


def test_local_source_records_digest(tmp_path):
    path = make_database(tmp_path / "tag.sqlite", [("tag", 0, "翻译", 1)])

    actual, info = acquire_database(tmp_path, config(), source=path)

    assert actual == path.resolve()
    assert info.commit == "local"
    assert info.sqlite_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()


def test_rejects_oversized_local_source(tmp_path):
    path = tmp_path / "tag.sqlite"
    path.write_bytes(b"1234")

    with pytest.raises(ValueError, match="size limit"):
        acquire_database(tmp_path, config(maximum_download_bytes=3), source=path)
