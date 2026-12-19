"""Tests for scripted and stdlib HTTP chat providers."""

import json
from typing import Any, Dict, List

import pytest

from rag_foundry.generation.gateway import (
    ChatMessage,
    GenerationRequest,
    ModelGateway,
)
from rag_foundry.generation.profiles import ModelProfile, ModelProfileRegistry
from rag_foundry.generation.providers import (
    EndpointDeploymentMismatchError,
    HttpChatProvider,
    ScriptedChatProvider,
    classify_endpoint,
    http_chat_provider_factory,
    scripted_provider_factory,
)

MESSAGES = [
    ChatMessage(role="system", content="Answer from evidence."),
    ChatMessage(role="user", content="What is the retention period?"),
]


class RecordingTransport:
    """Injected HTTP transport returning a canned JSON response."""

    def __init__(self, response: Dict[str, Any]) -> None:
        self.response = response
        self.requests: List[Dict[str, Any]] = []

    def __call__(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Dict[str, str],
        timeout: float,
    ) -> Dict[str, Any]:
        self.requests.append(
            {"url": url, "payload": payload, "headers": headers, "timeout": timeout}
        )
        return self.response


OLLAMA_RESPONSE = {
    "model": "llama3.1:8b",
    "message": {"role": "assistant", "content": "Seven years."},
    "done": True,
    "done_reason": "stop",
    "prompt_eval_count": 42,
    "eval_count": 5,
}

OPENAI_RESPONSE = {
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Seven years."},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 40, "completion_tokens": 4},
}


def _profile(**overrides: Any) -> ModelProfile:
    fields: Dict[str, Any] = {
        "profile_id": "balanced-local",
        "version": 1,
        "task": "chat_generation",
        "provider": "ollama",
        "model": "llama3.1:8b",
        "endpoint": "http://localhost:11434",
        "status": "approved",
    }
    fields.update(overrides)
    return ModelProfile(**fields)


class TestScriptedChatProvider:
    """Deterministic scripted provider."""

    def test_returns_responses_in_order_and_records_calls(self) -> None:
        provider = ScriptedChatProvider(["first", "second"])
        first = provider.complete(MESSAGES, {"temperature": 0}, "json")
        second = provider.complete(MESSAGES, {}, "text")
        assert (first.content, second.content) == ("first", "second")
        assert len(provider.calls) == 2
        assert provider.calls[0]["response_format"] == "json"
        assert first.prompt_tokens == 8
        assert first.completion_tokens == 1
        assert first.finish_reason == "stop"

    def test_exhausted_script_raises(self) -> None:
        provider = ScriptedChatProvider(["only"])
        provider.complete(MESSAGES, {}, "text")
        with pytest.raises(RuntimeError, match="exhausted"):
            provider.complete(MESSAGES, {}, "text")

    def test_callable_script(self) -> None:
        provider = ScriptedChatProvider(
            lambda messages, settings, fmt: messages[-1].content.upper()
        )
        result = provider.complete(MESSAGES, {}, "text")
        assert result.content == "WHAT IS THE RETENTION PERIOD?"

    @pytest.mark.asyncio
    async def test_factory_plugs_into_gateway(self) -> None:
        provider = ScriptedChatProvider(["scripted answer"])
        gateway = ModelGateway(
            registry=ModelProfileRegistry([_profile(provider="scripted")]),
            provider_factories={
                "scripted": scripted_provider_factory(provider)
            },
        )
        response = await gateway.generate(
            GenerationRequest(profile_id="balanced-local", messages=MESSAGES)
        )
        assert response.content == "scripted answer"
        assert response.invocation.completion_tokens == 2


class TestClassifyEndpoint:
    """Local versus remote endpoint classification."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:11434",
            "http://127.0.0.1:8000",
            "http://[::1]:8000",
            "http://10.2.3.4:8000",
            "http://192.168.1.20",
            "http://172.16.5.5",
            "http://vllm.internal:8000",
            "http://gpu.localhost",
        ],
    )
    def test_local_endpoints(self, url: str) -> None:
        assert classify_endpoint(url) == "local"

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.openai.com",
            "http://8.8.8.8",
            "https://models.example.com",
        ],
    )
    def test_remote_endpoints(self, url: str) -> None:
        assert classify_endpoint(url) == "remote"

    def test_explicit_local_hosts(self) -> None:
        url = "https://llm.bank.example"
        assert classify_endpoint(url) == "remote"
        assert classify_endpoint(url, local_hosts=["LLM.bank.example"]) == (
            "local"
        )

    def test_missing_host_rejected(self) -> None:
        with pytest.raises(ValueError, match="host"):
            classify_endpoint("not a url")


class TestHttpChatProvider:
    """Ollama and OpenAI-compatible payloads via injected transport."""

    def test_ollama_payload_and_parsing(self) -> None:
        transport = RecordingTransport(OLLAMA_RESPONSE)
        provider = HttpChatProvider(
            base_url="http://localhost:11434/",
            model="llama3.1:8b",
            api_style="ollama",
            transport=transport,
            timeout_seconds=12.0,
        )
        result = provider.complete(
            MESSAGES,
            {
                "temperature": 0.0,
                "max_tokens": 128,
                "top_p": 0.9,
                "seed": 7,
                "stop": ["</a>"],
                "num_ctx": 8192,
            },
            "json",
        )
        request = transport.requests[0]
        assert request["url"] == "http://localhost:11434/api/chat"
        assert request["timeout"] == 12.0
        payload = request["payload"]
        assert payload["model"] == "llama3.1:8b"
        assert payload["stream"] is False
        assert payload["format"] == "json"
        assert payload["messages"] == [
            {"role": "system", "content": "Answer from evidence."},
            {"role": "user", "content": "What is the retention period?"},
        ]
        assert payload["options"] == {
            "temperature": 0.0,
            "num_predict": 128,
            "top_p": 0.9,
            "seed": 7,
            "stop": ["</a>"],
            "num_ctx": 8192,
        }
        assert result.content == "Seven years."
        assert result.prompt_tokens == 42
        assert result.completion_tokens == 5
        assert result.finish_reason == "stop"

    def test_ollama_text_mode_omits_format(self) -> None:
        transport = RecordingTransport(OLLAMA_RESPONSE)
        provider = HttpChatProvider(
            "http://localhost:11434", "m", transport=transport
        )
        provider.complete(MESSAGES, {}, "text")
        assert "format" not in transport.requests[0]["payload"]
        assert "options" not in transport.requests[0]["payload"]

    def test_openai_payload_and_parsing(self) -> None:
        transport = RecordingTransport(OPENAI_RESPONSE)
        provider = HttpChatProvider(
            base_url="http://vllm.internal:8000",
            model="qwen2.5",
            api_style="openai",
            api_key="server-side-key",
            headers={"X-Trace": "1"},
            transport=transport,
        )
        result = provider.complete(
            MESSAGES, {"temperature": 0.1, "max_tokens": 64}, "json"
        )
        request = transport.requests[0]
        assert request["url"] == "http://vllm.internal:8000/v1/chat/completions"
        assert request["headers"]["Authorization"] == "Bearer server-side-key"
        assert request["headers"]["X-Trace"] == "1"
        assert request["headers"]["Content-Type"] == "application/json"
        payload = request["payload"]
        assert payload["model"] == "qwen2.5"
        assert payload["temperature"] == 0.1
        assert payload["max_tokens"] == 64
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["stream"] is False
        assert result.content == "Seven years."
        assert result.prompt_tokens == 40
        assert result.completion_tokens == 4

    def test_openai_text_mode_omits_response_format(self) -> None:
        transport = RecordingTransport(OPENAI_RESPONSE)
        provider = HttpChatProvider(
            "http://localhost:8000", "m", "openai", transport=transport
        )
        provider.complete(MESSAGES, {}, "text")
        assert "response_format" not in transport.requests[0]["payload"]

    def test_openai_missing_usage_tolerated(self) -> None:
        response = {
            "choices": [{"message": {"content": "x"}, "finish_reason": None}]
        }
        provider = HttpChatProvider(
            "http://localhost:8000",
            "m",
            "openai",
            transport=RecordingTransport(response),
        )
        result = provider.complete(MESSAGES, {}, "text")
        assert result.prompt_tokens is None
        assert result.finish_reason is None

    @pytest.mark.parametrize(
        "api_style,response",
        [
            ("ollama", {}),
            ("ollama", {"message": {"content": 5}}),
            ("openai", {"choices": []}),
            ("openai", {"choices": [{"message": {}}]}),
            ("openai", {"choices": "nope"}),
        ],
    )
    def test_malformed_responses_raise(
        self, api_style: str, response: Dict[str, Any]
    ) -> None:
        provider = HttpChatProvider(
            "http://localhost:1",
            "m",
            api_style,
            transport=RecordingTransport(response),
        )
        with pytest.raises(RuntimeError, match="response"):
            provider.complete(MESSAGES, {}, "text")

    def test_invalid_configuration(self) -> None:
        with pytest.raises(ValueError, match="api_style"):
            HttpChatProvider("http://localhost:1", "m", "grpc")
        with pytest.raises(ValueError, match="base_url"):
            HttpChatProvider("  ", "m")
        with pytest.raises(ValueError, match="model"):
            HttpChatProvider("http://localhost:1", " ")
        with pytest.raises(ValueError, match="timeout"):
            HttpChatProvider("http://localhost:1", "m", timeout_seconds=0)

    def test_default_transport_uses_stdlib(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import io
        import urllib.request

        seen: Dict[str, Any] = {}

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _urlopen(req: Any, timeout: float) -> Any:
            seen["url"] = req.full_url
            seen["body"] = json.loads(req.data.decode("utf-8"))
            return _Resp(json.dumps(OLLAMA_RESPONSE).encode("utf-8"))

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
        provider = HttpChatProvider("http://localhost:11434", "m")
        assert provider.complete(MESSAGES, {}, "text").content == "Seven years."
        assert seen["url"] == "http://localhost:11434/api/chat"
        assert seen["body"]["model"] == "m"


class TestHttpChatProviderFactory:
    """Factory building HTTP providers from approved profiles."""

    @pytest.mark.asyncio
    async def test_factory_builds_from_profile(self) -> None:
        transport = RecordingTransport(OLLAMA_RESPONSE)
        gateway = ModelGateway(
            registry=ModelProfileRegistry(
                [_profile(inference_settings={"temperature": 0.0})]
            ),
            provider_factories={
                "ollama": http_chat_provider_factory(
                    "ollama", transport=transport
                )
            },
        )
        response = await gateway.generate(
            GenerationRequest(profile_id="balanced-local", messages=MESSAGES)
        )
        assert response.content == "Seven years."
        assert response.invocation.prompt_tokens == 42
        assert transport.requests[0]["payload"]["model"] == "llama3.1:8b"

    def test_factory_requires_endpoint(self) -> None:
        factory = http_chat_provider_factory("ollama")
        with pytest.raises(ValueError, match="endpoint"):
            factory(_profile(endpoint=None))

    def test_local_profile_with_remote_endpoint_refused(self) -> None:
        factory = http_chat_provider_factory("openai")
        with pytest.raises(EndpointDeploymentMismatchError):
            factory(_profile(endpoint="https://api.openai.com"))

    def test_local_hosts_allow_institutional_endpoint(self) -> None:
        factory = http_chat_provider_factory(
            "openai", local_hosts=["llm.bank.example"]
        )
        provider = factory(_profile(endpoint="https://llm.bank.example"))
        assert isinstance(provider, HttpChatProvider)

    def test_remote_profile_with_remote_endpoint_built(self) -> None:
        factory = http_chat_provider_factory("openai")
        provider = factory(
            _profile(endpoint="https://api.openai.com", deployment="remote")
        )
        assert provider.endpoint_url == (
            "https://api.openai.com/v1/chat/completions"
        )
