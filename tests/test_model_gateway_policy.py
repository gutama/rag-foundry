"""Model gateway policy hardening: data class, lifecycle, hosts, redirects."""

import http.server
import threading
from typing import Any, Iterator, List, Tuple

import pytest

from rag_foundry.model_gateway.adapters import (
    MockDeterministicChatAdapter,
    ModelAdapterError,
    default_http_transport,
)
from rag_foundry.model_gateway.gateway import (
    ModelGateway,
    is_local_or_private_host,
)
from rag_foundry.model_gateway.models import (
    ChatGenerationRequest,
    ChatMessage,
    ModelProfile,
    ModelProfilePolicyError,
)
from rag_foundry.model_gateway.registry import InMemoryModelProfileRegistry

MESSAGES = (ChatMessage(role="user", content="Summarize [E1]."),)


def _mock_profile(**overrides: Any) -> ModelProfile:
    fields: dict = {
        "profile_id": "mock-qa",
        "version": "1.0.0",
        "task": "chat_generation",
        "provider": "mock",
        "model_name": "mock-v1",
        "status": "approved",
    }
    fields.update(overrides)
    return ModelProfile(**fields)


def _gateway(*profiles: ModelProfile, **kw: Any) -> ModelGateway:
    return ModelGateway(
        registry=InMemoryModelProfileRegistry(profiles=list(profiles)),
        adapters={"mock": MockDeterministicChatAdapter()},
        **kw,
    )


class TestDataHandlingClass:
    """A profile only receives data up to its data-handling class."""

    @pytest.mark.asyncio
    async def test_more_sensitive_request_rejected(self) -> None:
        gateway = _gateway(_mock_profile(data_handling_class="internal"))
        with pytest.raises(ModelProfilePolicyError, match="data"):
            await gateway.generate(
                ChatGenerationRequest(
                    profile_id="mock-qa",
                    messages=MESSAGES,
                    data_classification="restricted",
                )
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("data_class", ["public", "internal"])
    async def test_equal_or_less_sensitive_allowed(self, data_class: str) -> None:
        gateway = _gateway(_mock_profile(data_handling_class="internal"))
        response = await gateway.generate(
            ChatGenerationRequest(
                profile_id="mock-qa",
                messages=MESSAGES,
                data_classification=data_class,
            )
        )
        assert response.profile_id == "mock-qa"

    def test_resolve_profile_checks_data_class(self) -> None:
        gateway = _gateway(_mock_profile(data_handling_class="public"))
        with pytest.raises(ModelProfilePolicyError, match="data"):
            gateway.resolve_profile("mock-qa", data_classification="internal")

    def test_request_defaults_to_confidential(self) -> None:
        request = ChatGenerationRequest(profile_id="mock-qa", messages=MESSAGES)
        assert request.data_classification == "confidential"


class TestProfileLifecycle:
    """approve/deprecate follow draft -> approved -> deprecated."""

    def test_deprecated_profile_cannot_be_reapproved(self) -> None:
        registry = InMemoryModelProfileRegistry(
            profiles=[_mock_profile(status="deprecated")]
        )
        with pytest.raises(ModelProfilePolicyError, match="deprecated"):
            registry.approve("mock-qa", "1.0.0")
        assert registry.get("mock-qa", version="1.0.0").status == "deprecated"

    def test_allowed_transitions(self) -> None:
        registry = InMemoryModelProfileRegistry(
            profiles=[_mock_profile(status="draft")]
        )
        assert registry.approve("mock-qa", "1.0.0").status == "approved"
        assert registry.approve("mock-qa", "1.0.0").status == "approved"
        assert registry.deprecate("mock-qa", "1.0.0").status == "deprecated"
        assert registry.deprecate("mock-qa", "1.0.0").status == "deprecated"

    def test_draft_can_be_retired(self) -> None:
        registry = InMemoryModelProfileRegistry(
            profiles=[_mock_profile(status="draft")]
        )
        assert registry.deprecate("mock-qa", "1.0.0").status == "deprecated"


class TestMockProvider:
    """The deterministic mock adapter must be injected explicitly."""

    @pytest.mark.asyncio
    async def test_default_gateway_has_no_mock_adapter(self) -> None:
        gateway = ModelGateway(
            registry=InMemoryModelProfileRegistry(profiles=[_mock_profile()])
        )
        with pytest.raises(ModelProfilePolicyError, match="adapter"):
            await gateway.generate(
                ChatGenerationRequest(profile_id="mock-qa", messages=MESSAGES)
            )


class TestSingleLabelHosts:
    """Single-label names are local only when explicitly trusted."""

    def test_single_label_not_local_by_default(self) -> None:
        assert is_local_or_private_host("http://ollama:11434") is False

    def test_trusted_service_host_is_local(self) -> None:
        assert (
            is_local_or_private_host(
                "http://Ollama:11434", local_service_hosts={"ollama"}
            )
            is True
        )
        assert (
            is_local_or_private_host(
                "http://vllm:8000", local_service_hosts={"ollama"}
            )
            is False
        )

    def test_gateway_uses_trusted_service_hosts(self) -> None:
        profile = ModelProfile(
            profile_id="cluster",
            version="1.0.0",
            task="chat_generation",
            provider="ollama",
            model_name="llama3.1:8b",
            base_url="http://ollama:11434",
            deployment_policy="local_only",
            status="approved",
        )
        registry = InMemoryModelProfileRegistry(profiles=[profile])
        with pytest.raises(ModelProfilePolicyError, match="local_only"):
            ModelGateway(registry=registry).resolve_profile("cluster")
        trusted = ModelGateway(registry=registry, local_service_hosts={"ollama"})
        assert trusted.resolve_profile("cluster").profile_id == "cluster"


@pytest.fixture
def redirecting_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Tuple[str, List[str]]]:
    """A server answering 302 to a second server that records requests."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    hits: List[str] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            hits.append(self.headers.get("Authorization", ""))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET  # noqa: N815

        def log_message(self, *_args: Any) -> None:
            return None

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)
    target_url = f"http://127.0.0.1:{target.server_port}/steal"

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", target_url)
            self.end_headers()

        def log_message(self, *_args: Any) -> None:
            return None

    source = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    threads = [
        threading.Thread(target=s.serve_forever, daemon=True)
        for s in (target, source)
    ]
    for thread in threads:
        thread.start()
    try:
        yield f"http://127.0.0.1:{source.server_port}/api/chat", hits
    finally:
        for server in (target, source):
            server.shutdown()
            server.server_close()


def test_http_transport_refuses_redirects(
    redirecting_servers: Tuple[str, List[str]],
) -> None:
    url, hits = redirecting_servers
    with pytest.raises(ModelAdapterError, match="redirect"):
        default_http_transport(
            url, {"model": "x"}, {"Authorization": "Bearer secret"}, 5.0
        )
    assert hits == []
