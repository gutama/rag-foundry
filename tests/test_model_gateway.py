"""Tests for the model gateway and invocation records (ADR-0006)."""

import threading
from typing import Any, Dict, List, Optional

import pytest
from pydantic import ValidationError

from rag_foundry.generation.gateway import (
    ALLOWED_OVERRIDE_KEYS,
    ChatMessage,
    DataHandlingNotPermittedError,
    GenerationRequest,
    ModelGateway,
    ModelInvocationError,
    ProviderNotRegisteredError,
    ProviderResponse,
)
from rag_foundry.generation.profiles import (
    DeploymentPolicy,
    ModelProfile,
    ModelProfileRegistry,
    RemoteModelNotPermittedError,
    UnapprovedModelProfileError,
)


def _profile(**overrides: Any) -> ModelProfile:
    """Build an approved local chat profile."""
    fields: Dict[str, Any] = {
        "profile_id": "balanced-local",
        "version": 1,
        "task": "chat_generation",
        "provider": "fake",
        "model": "fake-model",
        "revision": "r1",
        "inference_settings": {"temperature": 0.2, "max_tokens": 256},
        "data_handling_class": "confidential",
        "status": "approved",
    }
    fields.update(overrides)
    return ModelProfile(**fields)


class FakeProvider:
    """Synchronous provider recording the calls it receives."""

    def __init__(self, profile: ModelProfile, content: str = "ok") -> None:
        self.profile = profile
        self.content = content
        self.calls: List[Dict[str, Any]] = []
        self.thread_ids: List[int] = []

    def complete(
        self,
        messages: List[ChatMessage],
        settings: Dict[str, Any],
        response_format: str,
    ) -> ProviderResponse:
        self.calls.append(
            {
                "messages": messages,
                "settings": settings,
                "response_format": response_format,
            }
        )
        self.thread_ids.append(threading.get_ident())
        return ProviderResponse(
            content=self.content,
            prompt_tokens=11,
            completion_tokens=3,
            finish_reason="stop",
        )


class FailingProvider:
    """Provider that always raises."""

    def __init__(self, profile: ModelProfile) -> None:
        self.profile = profile

    def complete(self, messages, settings, response_format):
        raise RuntimeError("backend down")


class AsyncProvider:
    """Provider exposing a native coroutine API."""

    def __init__(self, profile: ModelProfile) -> None:
        self.profile = profile

    def complete(self, messages, settings, response_format):
        raise AssertionError("sync path must not be used")

    async def acomplete(self, messages, settings, response_format):
        return ProviderResponse(content="async-ok")


def _request(**overrides: Any) -> GenerationRequest:
    fields: Dict[str, Any] = {
        "profile_id": "balanced-local",
        "messages": [ChatMessage(role="user", content="Hello")],
    }
    fields.update(overrides)
    return GenerationRequest(**fields)


def _gateway(
    profiles: Optional[List[ModelProfile]] = None,
    policy: Optional[DeploymentPolicy] = None,
) -> tuple:
    built: List[FakeProvider] = []

    def factory(profile: ModelProfile) -> FakeProvider:
        provider = FakeProvider(profile)
        built.append(provider)
        return provider

    gateway = ModelGateway(
        registry=ModelProfileRegistry(profiles or [_profile()]),
        policy=policy,
        provider_factories={"fake": factory},
    )
    return gateway, built


class TestRequestModels:
    """Request and message validation."""

    def test_messages_required(self) -> None:
        with pytest.raises(ValidationError):
            GenerationRequest(profile_id="balanced-local", messages=[])

    def test_message_role_validated(self) -> None:
        with pytest.raises(ValidationError):
            ChatMessage(role="tool", content="x")

    def test_override_keys_limited(self) -> None:
        assert "temperature" in ALLOWED_OVERRIDE_KEYS
        with pytest.raises(ValidationError, match="override"):
            _request(overrides={"endpoint": "http://evil.example"})


class TestModelGateway:
    """Gateway resolution, invocation and records."""

    @pytest.mark.asyncio
    async def test_generate_returns_content_and_invocation_record(
        self,
    ) -> None:
        gateway, built = _gateway()
        response = await gateway.generate(_request())
        assert response.content == "ok"
        record = response.invocation
        assert record.profile_id == "balanced-local"
        assert record.profile_version == 1
        assert record.provider == "fake"
        assert record.model == "fake-model"
        assert record.revision == "r1"
        assert record.task == "chat_generation"
        assert record.deployment == "local"
        assert record.prompt_tokens == 11
        assert record.completion_tokens == 3
        assert record.finish_reason == "stop"
        assert record.latency_ms >= 0.0
        assert record.response_format == "text"
        assert len(built) == 1

    @pytest.mark.asyncio
    async def test_settings_merge_profile_defaults_with_overrides(
        self,
    ) -> None:
        gateway, built = _gateway()
        response = await gateway.generate(
            _request(overrides={"temperature": 0.0}, response_format="json")
        )
        call = built[0].calls[0]
        assert call["settings"] == {"temperature": 0.0, "max_tokens": 256}
        assert call["response_format"] == "json"
        assert response.invocation.inference_settings == call["settings"]

    @pytest.mark.asyncio
    async def test_provider_built_once_per_profile_version(self) -> None:
        gateway, built = _gateway()
        await gateway.generate(_request())
        await gateway.generate(_request())
        assert len(built) == 1
        assert len(built[0].calls) == 2

    @pytest.mark.asyncio
    async def test_blocking_provider_offloaded_to_thread(self) -> None:
        gateway, built = _gateway()
        await gateway.generate(_request())
        assert built[0].thread_ids[0] != threading.get_ident()

    @pytest.mark.asyncio
    async def test_async_provider_used_natively(self) -> None:
        gateway = ModelGateway(
            registry=ModelProfileRegistry([_profile()]),
            provider_factories={"fake": AsyncProvider},
        )
        response = await gateway.generate(_request())
        assert response.content == "async-ok"
        assert response.invocation.prompt_tokens is None

    @pytest.mark.asyncio
    async def test_unapproved_profile_fails_closed(self) -> None:
        gateway, built = _gateway([_profile(status="draft")])
        with pytest.raises(UnapprovedModelProfileError):
            await gateway.generate(_request())
        assert built == []

    @pytest.mark.asyncio
    async def test_remote_profile_needs_policy(self) -> None:
        remote = _profile(deployment="remote")
        gateway, _ = _gateway([remote])
        with pytest.raises(RemoteModelNotPermittedError):
            await gateway.generate(_request())
        allowed, _ = _gateway(
            [remote],
            policy=DeploymentPolicy(
                allow_remote=True, allowed_remote_providers=("fake",)
            ),
        )
        response = await allowed.generate(_request())
        assert response.invocation.deployment == "remote"

    @pytest.mark.asyncio
    async def test_data_classification_above_profile_refused(self) -> None:
        gateway, built = _gateway()
        with pytest.raises(DataHandlingNotPermittedError):
            await gateway.generate(_request(data_classification="restricted"))
        assert built == []

    @pytest.mark.asyncio
    async def test_unregistered_provider_fails_closed(self) -> None:
        gateway = ModelGateway(
            registry=ModelProfileRegistry([_profile(provider="ollama")]),
        )
        with pytest.raises(ProviderNotRegisteredError):
            await gateway.generate(_request())

    @pytest.mark.asyncio
    async def test_register_provider_factory(self) -> None:
        gateway = ModelGateway(
            registry=ModelProfileRegistry([_profile()]),
        )
        gateway.register_provider_factory("fake", FakeProvider)
        response = await gateway.generate(_request())
        assert response.content == "ok"

    @pytest.mark.asyncio
    async def test_provider_failure_wrapped_without_fallback(self) -> None:
        backup = _profile(profile_id="backup", provider="fake")
        gateway = ModelGateway(
            registry=ModelProfileRegistry(
                [_profile(provider="broken"), backup]
            ),
            provider_factories={
                "broken": FailingProvider,
                "fake": FakeProvider,
            },
        )
        with pytest.raises(ModelInvocationError, match="balanced-local@v1"):
            await gateway.generate(_request())

    @pytest.mark.asyncio
    async def test_pinned_version_used(self) -> None:
        gateway, built = _gateway(
            [_profile(version=1), _profile(version=2, model="newer")]
        )
        response = await gateway.generate(_request(profile_version=1))
        assert response.invocation.model == "fake-model"
        latest = await gateway.generate(_request())
        assert latest.invocation.model == "newer"
        assert len(built) == 2

    @pytest.mark.asyncio
    async def test_task_override_resolves_matching_profile(self) -> None:
        judge = _profile(profile_id="judge", task="evaluation_judge")
        gateway, _ = _gateway([judge])
        response = await gateway.generate(
            _request(profile_id="judge", task="evaluation_judge")
        )
        assert response.invocation.task == "evaluation_judge"

    @pytest.mark.asyncio
    async def test_invocation_ids_unique(self) -> None:
        gateway, _ = _gateway()
        first = await gateway.generate(_request())
        second = await gateway.generate(_request())
        assert first.invocation.invocation_id != second.invocation.invocation_id

    def test_policy_exposed(self) -> None:
        gateway, _ = _gateway()
        assert gateway.policy.allow_remote is False
