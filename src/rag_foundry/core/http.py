"""Minimal stdlib JSON-over-HTTP client shared by model adapters.

Keeps local and air-gapped deployments free of third-party HTTP clients.
"""

import json
import urllib.error
import urllib.request
from typing import Any, Callable, Dict

HttpTransport = Callable[
    [str, Dict[str, Any], Dict[str, str], float],
    Dict[str, Any],
]


def post_json(
    url: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
    timeout: float,
    service: str = "HTTP",
) -> Dict[str, Any]:
    """Send a JSON POST request and return the decoded JSON object.

    Args:
        url: Target HTTP/HTTPS endpoint URL.
        payload: JSON-serializable request dictionary.
        headers: HTTP headers to attach to the request.
        timeout: Request timeout in seconds.
        service: Label used in error messages (e.g. ``"Embedding"``).

    Returns:
        Decoded JSON response dictionary.

    Raises:
        RuntimeError: If the request fails or the body is not a JSON object.
    """
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"{service} HTTP request failed ({exc.code}): {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"{service} HTTP connection error: {exc.reason}"
        ) from exc

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"{service} endpoint returned invalid JSON: {exc}"
        ) from exc

    if not isinstance(parsed, dict):
        raise RuntimeError(
            f"{service} endpoint JSON response must be an object."
        )
    return parsed
