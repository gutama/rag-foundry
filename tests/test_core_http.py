"""Tests for the shared stdlib JSON-over-HTTP helper."""

import io
import urllib.error
import urllib.request
from typing import Any

import pytest

from rag_foundry.core.http import post_json

URL = "http://localhost:11434/api/chat"


class _Resp(io.BytesIO):
    """Context-manager response body."""

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *args: Any) -> bool:
        return False


def test_post_json_returns_object(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def _urlopen(req: Any, timeout: float) -> _Resp:
        seen["method"] = req.get_method()
        seen["timeout"] = timeout
        seen["content_type"] = req.get_header("Content-type")
        return _Resp(b'{"ok": true}')

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    result = post_json(
        URL, {"a": 1}, {"Content-Type": "application/json"}, 3.0
    )
    assert result == {"ok": True}
    assert seen == {
        "method": "POST",
        "timeout": 3.0,
        "content_type": "application/json",
    }


def test_post_json_labels_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def _http_error(req: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError(
            URL, 503, "busy", hdrs=None, fp=io.BytesIO(b"overloaded")
        )

    monkeypatch.setattr(urllib.request, "urlopen", _http_error)
    with pytest.raises(RuntimeError, match=r"Chat HTTP request failed \(503\)"):
        post_json(URL, {}, {}, 1.0, service="Chat")

    def _url_error(req: Any, timeout: float) -> Any:
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", _url_error)
    with pytest.raises(RuntimeError, match="Chat HTTP connection error"):
        post_json(URL, {}, {}, 1.0, service="Chat")

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout: _Resp(b"<html>")
    )
    with pytest.raises(RuntimeError, match="invalid JSON"):
        post_json(URL, {}, {}, 1.0)

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout: _Resp(b"[]")
    )
    with pytest.raises(RuntimeError, match="HTTP endpoint JSON response"):
        post_json(URL, {}, {}, 1.0)
