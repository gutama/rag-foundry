"""Model gateway: the single path from domain code to models (ADR-0006).

Domain services never build provider clients. They send a
``GenerationRequest`` naming an approved profile; the gateway resolves the
profile fail-closed, checks the request's data classification against the
profile's data-handling class, builds the provider through a registered
factory, and returns the output with a ``ModelInvocationRecord`` that traces
can store. A provider failure is raised, never retried on another profile.
"""

import asyncio
import inspect
import time
import uuid
from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Protocol,
    Tuple,
    runtime_checkable,
)

from pydantic import BaseModel, ConfigDict, Field, field_validator

from rag_foundry.generation.profiles import (
    DataHandlingClass,
    DeploymentClass,
    DeploymentPolicy,
    ModelProfile,
    ModelProfileRegistry,
    ModelTask,
)

ResponseFormat = Literal["text", "json"]

ALLOWED_OVERRIDE_KEYS = frozenset(
    {"temperature", "max_tokens", "top_p", "seed", "stop"}
)


class ModelGatewayError(Exception):
    """Base class for gateway failures outside profile resolution."""


class ProviderNotRegisteredError(ModelGatewayError):
    """Raised when no factory is registered for a profile's provider."""


class DataHandlingNotPermittedError(ModelGatewayError):
    """Raised when data is more sensitive than a profile may receive."""


class ModelInvocationError(ModelGatewayError):
    """Raised when the provider call itself fails."""


class ChatMessage(BaseModel):
    """One chat turn sent to a generation model."""

    model_config = ConfigDict(frozen=True)

    role: Literal["system", "user", "assistant"] = Field(description="Role")
    content: str = Field(description="Message text")


class GenerationRequest(BaseModel):
    """A request to run an approved model profile."""

    profile_id: str = Field(description="Approved profile slug")
    profile_version: Optional[int] = Field(
        default=None, ge=1, description="Pin a profile version"
    )
    task: ModelTask = Field(
        default="chat_generation", description="Task the caller needs"
    )
    messages: List[ChatMessage] = Field(
        min_length=1, description="Chat messages"
    )
    overrides: Dict[str, Any] = Field(
        default_factory=dict,
        description="Per-request inference overrides (allow-listed keys)",
    )
    response_format: ResponseFormat = Field(
        default="text", description="Ask the model for text or JSON"
    )
    data_classification: DataHandlingClass = Field(
        default="internal",
        description="Most sensitive data class contained in the messages",
    )

    @field_validator("overrides")
    @classmethod
    def _check_overrides(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        """Allow only inference knobs; never endpoints, keys or models."""
        unknown = sorted(set(value) - ALLOWED_OVERRIDE_KEYS)
        if unknown:
            raise ValueError(
                f"Unsupported inference override(s): {unknown}. "
                f"Allowed: {sorted(ALLOWED_OVERRIDE_KEYS)}"
            )
        return value


class ProviderResponse(BaseModel):
    """Raw output a provider adapter returns to the gateway."""

    content: str = Field(description="Generated text")
    prompt_tokens: Optional[int] = Field(default=None, ge=0)
    completion_tokens: Optional[int] = Field(default=None, ge=0)
    finish_reason: Optional[str] = Field(default=None)


@runtime_checkable
class ChatProvider(Protocol):
    """Provider adapter contract.

    Adapters implement blocking ``complete``; they may also offer a native
    coroutine ``acomplete`` which the gateway then prefers.
    """

    def complete(
        self,
        messages: List[ChatMessage],
        settings: Dict[str, Any],
        response_format: str,
    ) -> ProviderResponse:
        """Run one chat completion."""
        ...


ProviderFactory = Callable[[ModelProfile], ChatProvider]


class ModelInvocationRecord(BaseModel):
    """Reproducibility record of one model call."""

    model_config = ConfigDict(frozen=True)

    invocation_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    profile_id: str
    profile_version: int
    task: ModelTask
    provider: str
    model: str
    revision: Optional[str] = None
    deployment: DeploymentClass
    data_handling_class: DataHandlingClass
    data_classification: DataHandlingClass
    inference_settings: Dict[str, Any] = Field(default_factory=dict)
    response_format: ResponseFormat
    started_at: datetime
    latency_ms: float = Field(ge=0.0)
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    finish_reason: Optional[str] = None


class GenerationResponse(BaseModel):
    """Gateway output: generated text plus its invocation record."""

    content: str
    invocation: ModelInvocationRecord


class ModelGateway:
    """Resolves approved profiles and invokes their providers."""

    def __init__(
        self,
        registry: ModelProfileRegistry,
        policy: Optional[DeploymentPolicy] = None,
        provider_factories: Optional[Mapping[str, ProviderFactory]] = None,
    ) -> None:
        """Initialize the gateway.

        Args:
            registry: Registry of versioned model profiles.
            policy: Deployment policy; local-only if omitted.
            provider_factories: Provider slug to adapter factory.
        """
        self.registry = registry
        self.policy = policy or DeploymentPolicy()
        self._factories: Dict[str, ProviderFactory] = dict(
            provider_factories or {}
        )
        self._providers: Dict[Tuple[str, int], ChatProvider] = {}

    def register_provider_factory(
        self, provider: str, factory: ProviderFactory
    ) -> None:
        """Register the adapter factory for a provider slug.

        Args:
            provider: Provider slug used in profiles.
            factory: Callable building an adapter from a profile.
        """
        self._factories[provider] = factory

    def _provider_for(self, profile: ModelProfile) -> ChatProvider:
        """Return the cached adapter for a profile version."""
        key = (profile.profile_id, profile.version)
        if key not in self._providers:
            factory = self._factories.get(profile.provider)
            if factory is None:
                raise ProviderNotRegisteredError(
                    f"No provider adapter registered for "
                    f"{profile.provider!r} (profile {profile.key})."
                )
            self._providers[key] = factory(profile)
        return self._providers[key]

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        """Run a request through its approved profile.

        Args:
            request: Generation request.

        Returns:
            Generated content and the invocation record.

        Raises:
            ModelProfileError: The profile does not resolve (fail closed).
            DataHandlingNotPermittedError: Data too sensitive for profile.
            ProviderNotRegisteredError: No adapter for the provider.
            ModelInvocationError: The provider call failed.
        """
        profile = self.registry.resolve(
            request.profile_id,
            task=request.task,
            policy=self.policy,
            version=request.profile_version,
        )
        if not profile.permits_data(request.data_classification):
            raise DataHandlingNotPermittedError(
                f"Model profile {profile.key} may receive "
                f"{profile.data_handling_class!r} data, not "
                f"{request.data_classification!r}."
            )
        provider = self._provider_for(profile)
        settings = {**profile.inference_settings, **request.overrides}

        started_at = datetime.now(timezone.utc)
        start = time.perf_counter()
        try:
            acomplete = getattr(provider, "acomplete", None)
            if acomplete is not None and inspect.iscoroutinefunction(
                acomplete
            ):
                result = await acomplete(
                    list(request.messages), settings, request.response_format
                )
            else:
                result = await asyncio.to_thread(
                    provider.complete,
                    list(request.messages),
                    settings,
                    request.response_format,
                )
        except Exception as exc:
            raise ModelInvocationError(
                f"Model profile {profile.key} invocation failed: {exc}"
            ) from exc
        latency_ms = round((time.perf_counter() - start) * 1000.0, 3)

        record = ModelInvocationRecord(
            profile_id=profile.profile_id,
            profile_version=profile.version,
            task=profile.task,
            provider=profile.provider,
            model=profile.model,
            revision=profile.revision,
            deployment=profile.deployment,
            data_handling_class=profile.data_handling_class,
            data_classification=request.data_classification,
            inference_settings=settings,
            response_format=request.response_format,
            started_at=started_at,
            latency_ms=latency_ms,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            finish_reason=result.finish_reason,
        )
        return GenerationResponse(content=result.content, invocation=record)
