"""Grounded generation plane: model gateway, answers and citations.

Implements ARCHITECTURE.md §15-16 under ADR-0006 (model gateway and approved
profiles), ADR-0013 (curated versus extracted knowledge) and ADR-0020
(citation validation, terminology consistency and abstention).
"""

from rag_foundry.generation.gateway import (
    ALLOWED_OVERRIDE_KEYS,
    ChatMessage,
    ChatProvider,
    DataHandlingNotPermittedError,
    GenerationRequest,
    GenerationResponse,
    ModelGateway,
    ModelGatewayError,
    ModelInvocationError,
    ModelInvocationRecord,
    ProviderFactory,
    ProviderNotRegisteredError,
    ProviderResponse,
)
from rag_foundry.generation.providers import (
    EndpointDeploymentMismatchError,
    HttpChatProvider,
    ScriptedChatProvider,
    classify_endpoint,
    http_chat_provider_factory,
    scripted_provider_factory,
)
from rag_foundry.generation.profiles import (
    DataHandlingClass,
    DeploymentClass,
    DeploymentPolicy,
    ModelProfile,
    ModelProfileError,
    ModelProfileNotFoundError,
    ModelProfileRegistry,
    ModelProfileTaskMismatchError,
    ModelTask,
    ProfileLifecycleError,
    ProfileStatus,
    RemoteModelNotPermittedError,
    UnapprovedModelProfileError,
)

__all__ = [
    "ALLOWED_OVERRIDE_KEYS",
    "ChatMessage",
    "ChatProvider",
    "DataHandlingNotPermittedError",
    "GenerationRequest",
    "GenerationResponse",
    "ModelGateway",
    "ModelGatewayError",
    "ModelInvocationError",
    "ModelInvocationRecord",
    "ProviderFactory",
    "ProviderNotRegisteredError",
    "ProviderResponse",
    "DataHandlingClass",
    "DeploymentClass",
    "DeploymentPolicy",
    "EndpointDeploymentMismatchError",
    "HttpChatProvider",
    "ModelProfile",
    "ModelProfileError",
    "ModelProfileNotFoundError",
    "ModelProfileRegistry",
    "ModelProfileTaskMismatchError",
    "ModelTask",
    "ProfileLifecycleError",
    "ProfileStatus",
    "RemoteModelNotPermittedError",
    "ScriptedChatProvider",
    "UnapprovedModelProfileError",
    "classify_endpoint",
    "http_chat_provider_factory",
    "scripted_provider_factory",
]
