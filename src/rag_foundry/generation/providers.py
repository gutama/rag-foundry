"""Chat provider adapters for the model gateway (ADR-0006).

``HttpChatProvider`` talks to local or private Ollama (``/api/chat``) and
OpenAI-compatible (``/v1/chat/completions``, e.g. vLLM) servers using only
the standard library. ``ScriptedChatProvider`` returns deterministic output
for tests and conformance checks. Factories build adapters from approved
profiles so domain code never constructs them directly.
"""

import ipaddress
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Union,
)
from urllib.parse import urlparse

from rag_foundry.core.http import HttpTransport, post_json
from rag_foundry.generation.gateway import (
    ChatMessage,
    ModelGatewayError,
    ProviderFactory,
    ProviderResponse,
)
from rag_foundry.generation.profiles import DeploymentClass, ModelProfile

ScriptFunction = Callable[[List[ChatMessage], Dict[str, Any], str], str]

_LOCAL_SUFFIXES = (".localhost", ".internal")


class EndpointDeploymentMismatchError(ModelGatewayError):
    """Raised when a profile labelled local points at a remote endpoint."""


def classify_endpoint(
    url: str, local_hosts: Iterable[str] = ()
) -> DeploymentClass:
    """Classify an endpoint URL as local (private network) or remote.

    Loopback and private-range IP addresses, ``localhost``, ``*.localhost``
    and ``*.internal`` names, and any explicitly listed host count as local.

    Args:
        url: Endpoint URL.
        local_hosts: Extra host names operated inside the institution.

    Returns:
        ``"local"`` or ``"remote"``.

    Raises:
        ValueError: If the URL has no host.
    """
    host = urlparse(url).hostname
    if not host:
        raise ValueError(f"Endpoint URL has no host: {url!r}")
    host = host.lower()
    if host in {h.lower() for h in local_hosts}:
        return "local"
    if host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        return "local"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "remote"
    if address.is_loopback or address.is_private:
        return "local"
    return "remote"


def _word_count(text: str) -> int:
    """Return a whitespace token count used as a token estimate."""
    return len(text.split())


class ScriptedChatProvider:
    """Deterministic provider returning scripted responses in order."""

    def __init__(
        self, script: Union[Sequence[str], ScriptFunction]
    ) -> None:
        """Initialize the scripted provider.

        Args:
            script: Responses returned in order, or a function computing a
                response from (messages, settings, response_format).
        """
        self._function: Optional[ScriptFunction] = (
            script if callable(script) else None
        )
        self._responses: List[str] = (
            [] if callable(script) else list(script)
        )
        self.calls: List[Dict[str, Any]] = []

    def complete(
        self,
        messages: List[ChatMessage],
        settings: Dict[str, Any],
        response_format: str,
    ) -> ProviderResponse:
        """Return the next scripted response.

        Args:
            messages: Chat messages.
            settings: Inference settings.
            response_format: ``"text"`` or ``"json"``.

        Returns:
            Scripted provider response with word-count token estimates.

        Raises:
            RuntimeError: If a response list is exhausted.
        """
        self.calls.append(
            {
                "messages": list(messages),
                "settings": dict(settings),
                "response_format": response_format,
            }
        )
        if self._function is not None:
            content = self._function(messages, settings, response_format)
        else:
            if not self._responses:
                raise RuntimeError("Scripted chat provider is exhausted.")
            content = self._responses.pop(0)
        return ProviderResponse(
            content=content,
            prompt_tokens=sum(_word_count(m.content) for m in messages),
            completion_tokens=_word_count(content),
            finish_reason="stop",
        )


def scripted_provider_factory(
    provider: ScriptedChatProvider,
) -> ProviderFactory:
    """Return a factory that always yields the given scripted provider.

    Args:
        provider: Shared scripted provider instance.

    Returns:
        Provider factory for ``ModelGateway``.
    """

    def factory(profile: ModelProfile) -> ScriptedChatProvider:
        """Return the shared scripted provider."""
        del profile
        return provider

    return factory


_OLLAMA_OPTION_NAMES = {"max_tokens": "num_predict"}


class HttpChatProvider:
    """Chat adapter for Ollama and OpenAI-compatible HTTP servers."""

    _API_STYLES = frozenset({"ollama", "openai"})

    def __init__(
        self,
        base_url: str,
        model: str,
        api_style: str = "ollama",
        api_key: Optional[str] = None,
        timeout_seconds: float = 60.0,
        headers: Optional[Dict[str, str]] = None,
        transport: Optional[HttpTransport] = None,
    ) -> None:
        """Initialize the HTTP chat provider.

        Args:
            base_url: Server base URL.
            model: Model name served by the endpoint.
            api_style: ``"ollama"`` or ``"openai"`` payload format.
            api_key: Server-side bearer token, if the endpoint needs one.
            timeout_seconds: Request timeout.
            headers: Extra HTTP headers.
            transport: Override for the stdlib JSON POST transport.

        Raises:
            ValueError: If the configuration is invalid.
        """
        style = api_style.strip().lower()
        if style not in self._API_STYLES:
            raise ValueError(
                f"Unsupported api_style {api_style!r}; "
                "expected 'ollama' or 'openai'."
            )
        if not base_url or not base_url.strip():
            raise ValueError("base_url must be a non-empty string.")
        if not model or not model.strip():
            raise ValueError("model must be a non-empty string.")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive.")
        self.api_style = style
        self.base_url = base_url.strip().rstrip("/")
        self.model = model.strip()
        self.timeout_seconds = timeout_seconds
        self._api_key = api_key
        self._headers = dict(headers or {})
        self._transport = transport

    @property
    def endpoint_url(self) -> str:
        """Return the chat completion URL for the API style."""
        if self.api_style == "ollama":
            return f"{self.base_url}/api/chat"
        return f"{self.base_url}/v1/chat/completions"

    def _build_headers(self) -> Dict[str, str]:
        """Build request headers including optional bearer auth."""
        headers = {"Content-Type": "application/json"}
        headers.update(self._headers)
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def build_payload(
        self,
        messages: List[ChatMessage],
        settings: Dict[str, Any],
        response_format: str,
    ) -> Dict[str, Any]:
        """Build the provider-specific JSON request body.

        Args:
            messages: Chat messages.
            settings: Inference settings.
            response_format: ``"text"`` or ``"json"``.

        Returns:
            Request payload.
        """
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": m.role, "content": m.content} for m in messages
            ],
            "stream": False,
        }
        if self.api_style == "ollama":
            options = {
                _OLLAMA_OPTION_NAMES.get(key, key): value
                for key, value in settings.items()
            }
            if options:
                payload["options"] = options
            if response_format == "json":
                payload["format"] = "json"
        else:
            payload.update(settings)
            if response_format == "json":
                payload["response_format"] = {"type": "json_object"}
        return payload

    def parse_response(self, response: Dict[str, Any]) -> ProviderResponse:
        """Extract content and usage from a provider response.

        Args:
            response: Decoded JSON response.

        Returns:
            Normalized provider response.

        Raises:
            RuntimeError: If the response is malformed.
        """
        if self.api_style == "ollama":
            message = response.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, str):
                raise RuntimeError(
                    "Ollama chat response is missing message.content."
                )
            return ProviderResponse(
                content=content,
                prompt_tokens=response.get("prompt_eval_count"),
                completion_tokens=response.get("eval_count"),
                finish_reason=response.get("done_reason"),
            )

        choices = response.get("choices")
        if not isinstance(choices, list) or not choices:
            raise RuntimeError(
                "OpenAI-compatible chat response has no choices."
            )
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise RuntimeError(
                "OpenAI-compatible chat response is missing message.content."
            )
        usage = response.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        return ProviderResponse(
            content=content,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            finish_reason=choice.get("finish_reason"),
        )

    def complete(
        self,
        messages: List[ChatMessage],
        settings: Dict[str, Any],
        response_format: str,
    ) -> ProviderResponse:
        """Run one blocking chat completion.

        Args:
            messages: Chat messages.
            settings: Inference settings.
            response_format: ``"text"`` or ``"json"``.

        Returns:
            Normalized provider response.

        Raises:
            RuntimeError: On transport failure or malformed response.
        """
        payload = self.build_payload(messages, settings, response_format)
        headers = self._build_headers()
        if self._transport is not None:
            raw = self._transport(
                self.endpoint_url, payload, headers, self.timeout_seconds
            )
        else:
            raw = post_json(
                self.endpoint_url,
                payload,
                headers,
                self.timeout_seconds,
                service="Chat",
            )
        return self.parse_response(raw)


def http_chat_provider_factory(
    api_style: str,
    transport: Optional[HttpTransport] = None,
    local_hosts: Iterable[str] = (),
    api_key: Optional[str] = None,
    timeout_seconds: float = 60.0,
) -> ProviderFactory:
    """Return a factory building ``HttpChatProvider`` from profiles.

    A profile labelled ``local`` whose endpoint classifies as remote is
    refused, so a mislabelled profile cannot send data off-network.

    Args:
        api_style: ``"ollama"`` or ``"openai"``.
        transport: Optional transport override (tests).
        local_hosts: Institution-operated host names counted as local.
        api_key: Server-side bearer token.
        timeout_seconds: Request timeout.

    Returns:
        Provider factory for ``ModelGateway``.
    """
    hosts = tuple(local_hosts)

    def factory(profile: ModelProfile) -> HttpChatProvider:
        """Build an HTTP chat provider for an approved profile."""
        if profile.endpoint is None:
            raise ValueError(
                f"Model profile {profile.key} has no endpoint configured."
            )
        actual = classify_endpoint(profile.endpoint, hosts)
        if profile.deployment == "local" and actual == "remote":
            raise EndpointDeploymentMismatchError(
                f"Model profile {profile.key} is labelled local but its "
                f"endpoint {profile.endpoint!r} is remote."
            )
        return HttpChatProvider(
            base_url=profile.endpoint,
            model=profile.model,
            api_style=api_style,
            api_key=api_key,
            timeout_seconds=timeout_seconds,
            transport=transport,
        )

    return factory
