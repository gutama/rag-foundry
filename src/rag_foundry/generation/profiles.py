"""Approved, versioned model profiles and deployment policy (ADR-0006).

Every model-mediated stage selects its model through a server-controlled
profile. A profile names the task, provider, model and revision, inference
settings, the most sensitive data class it may receive, and whether it runs
locally or remotely. Resolution fails closed: an unknown, draft or retired
profile, a task mismatch, or a remote profile the deployment policy does not
explicitly allow all raise instead of falling back to another profile.
"""

import re
from typing import Any, Dict, Iterable, List, Literal, Optional, Tuple
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

ModelTask = Literal[
    "chat_generation",
    "embedding",
    "reranking",
    "metadata_extraction",
    "taxonomy_classification",
    "entity_extraction",
    "entity_resolution",
    "multimodal_extraction",
    "evaluation_judge",
]
ProfileStatus = Literal["draft", "approved", "retired"]
DeploymentClass = Literal["local", "remote"]
DataHandlingClass = Literal["public", "internal", "confidential", "restricted"]

DATA_CLASS_RANK: Dict[str, int] = {
    "public": 0,
    "internal": 1,
    "confidential": 2,
    "restricted": 3,
}

_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class ModelProfileError(Exception):
    """Base class for model profile resolution and lifecycle failures."""


class ModelProfileNotFoundError(ModelProfileError):
    """Raised when a profile id or version is not registered."""


class UnapprovedModelProfileError(ModelProfileError):
    """Raised when a profile exists but is not approved for use."""


class ModelProfileTaskMismatchError(ModelProfileError):
    """Raised when a profile is resolved for a task it does not serve."""


class RemoteModelNotPermittedError(ModelProfileError):
    """Raised when a remote profile is not allowed by deployment policy."""


class ProfileLifecycleError(ModelProfileError):
    """Raised on an invalid profile status transition."""


def _is_json_scalar(value: Any) -> bool:
    """Return True for JSON scalars and lists of JSON scalars."""
    scalar = (str, int, float, bool, type(None))
    if isinstance(value, scalar):
        return True
    if isinstance(value, list):
        return all(isinstance(item, scalar) for item in value)
    return False


class ModelProfile(BaseModel):
    """An approved, versioned model configuration for one task."""

    model_config = ConfigDict(frozen=True)

    profile_id: str = Field(description="Stable profile slug")
    version: int = Field(ge=1, description="Profile version")
    task: ModelTask = Field(description="Task this profile serves")
    provider: str = Field(description="Provider adapter slug")
    model: str = Field(description="Model identifier at the provider")
    revision: Optional[str] = Field(
        default=None, description="Pinned model revision or digest"
    )
    tokenizer: Optional[str] = Field(
        default=None, description="Tokenizer identifier, if relevant"
    )
    endpoint: Optional[str] = Field(
        default=None, description="Server-controlled provider base URL"
    )
    inference_settings: Dict[str, Any] = Field(
        default_factory=dict,
        description="Default inference settings (temperature, max_tokens)",
    )
    data_handling_class: DataHandlingClass = Field(
        default="internal",
        description="Most sensitive data class this profile may receive",
    )
    deployment: DeploymentClass = Field(
        default="local", description="Local or remote execution"
    )
    status: ProfileStatus = Field(default="draft", description="Lifecycle")
    description: str = Field(default="", description="Human description")

    @field_validator("profile_id", "provider")
    @classmethod
    def _check_slug(cls, value: str) -> str:
        """Require lowercase slugs for ids and provider names."""
        if not _SLUG.match(value):
            raise ValueError(
                f"{value!r} must be a lowercase slug "
                "(letters, digits, '.', '_', '-')"
            )
        return value

    @field_validator("model")
    @classmethod
    def _check_model(cls, value: str) -> str:
        """Require a non-blank model identifier."""
        stripped = value.strip()
        if not stripped:
            raise ValueError("model must not be blank")
        return stripped

    @field_validator("endpoint")
    @classmethod
    def _check_endpoint(cls, value: Optional[str]) -> Optional[str]:
        """Require an http(s) URL with a host when an endpoint is set."""
        if value is None:
            return None
        parsed = urlparse(value.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"endpoint must be an http(s) URL: {value!r}")
        return value.strip().rstrip("/")

    @field_validator("inference_settings")
    @classmethod
    def _check_settings(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        """Restrict inference settings to JSON scalars or scalar lists."""
        for key, item in value.items():
            if not _is_json_scalar(item):
                raise ValueError(
                    f"inference setting {key!r} must be a JSON scalar "
                    "or a list of scalars"
                )
        return value

    @property
    def key(self) -> str:
        """Return the unique ``<profile_id>@v<version>`` key."""
        return f"{self.profile_id}@v{self.version}"

    @property
    def is_approved(self) -> bool:
        """Return True if the profile may be used."""
        return self.status == "approved"

    def permits_data(self, classification: str) -> bool:
        """Check whether data of a classification may be sent to this model.

        Args:
            classification: Data class of the content to be sent.

        Returns:
            True if the profile's data-handling class covers it.

        Raises:
            ValueError: If the classification is unknown.
        """
        if classification not in DATA_CLASS_RANK:
            raise ValueError(f"Unknown data classification: {classification!r}")
        return (
            DATA_CLASS_RANK[classification]
            <= DATA_CLASS_RANK[self.data_handling_class]
        )


class DeploymentPolicy(BaseModel):
    """Server-side policy deciding whether remote profiles may run.

    Remote execution needs both ``allow_remote`` and the provider named in
    ``allowed_remote_providers``; neither alone is enough.
    """

    model_config = ConfigDict(frozen=True)

    allow_remote: bool = Field(
        default=False, description="Whether any remote profile may run"
    )
    allowed_remote_providers: Tuple[str, ...] = Field(
        default=(), description="Remote providers explicitly allowed"
    )

    def permits(self, profile: ModelProfile) -> bool:
        """Return True if the profile's deployment class is allowed.

        Args:
            profile: Profile to check.

        Returns:
            True for local profiles, or remote ones explicitly allowed.
        """
        if profile.deployment == "local":
            return True
        return (
            self.allow_remote
            and profile.provider in self.allowed_remote_providers
        )


_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "draft": ("approved", "retired"),
    "approved": ("retired",),
    "retired": (),
}


class ModelProfileRegistry:
    """In-memory registry of versioned model profiles."""

    def __init__(self, profiles: Iterable[ModelProfile] = ()) -> None:
        """Initialize the registry.

        Args:
            profiles: Profiles to register up front.
        """
        self._profiles: Dict[Tuple[str, int], ModelProfile] = {}
        for profile in profiles:
            self.register(profile)

    def register(self, profile: ModelProfile) -> None:
        """Register a profile version.

        Args:
            profile: Profile to add.

        Raises:
            ModelProfileError: If that id and version already exist.
        """
        key = (profile.profile_id, profile.version)
        if key in self._profiles:
            raise ModelProfileError(
                f"Model profile {profile.key} is already registered."
            )
        self._profiles[key] = profile

    def _versions(self, profile_id: str) -> List[ModelProfile]:
        """Return all versions of a profile, oldest first."""
        versions = [
            p for (pid, _), p in self._profiles.items() if pid == profile_id
        ]
        if not versions:
            raise ModelProfileNotFoundError(
                f"Model profile {profile_id!r} is not registered."
            )
        return sorted(versions, key=lambda p: p.version)

    def get(self, profile_id: str, version: Optional[int] = None) -> ModelProfile:
        """Return a profile version regardless of status.

        Args:
            profile_id: Profile slug.
            version: Specific version; the highest one if omitted.

        Returns:
            The registered profile.

        Raises:
            ModelProfileNotFoundError: If it is not registered.
        """
        versions = self._versions(profile_id)
        if version is None:
            return versions[-1]
        for profile in versions:
            if profile.version == version:
                return profile
        raise ModelProfileNotFoundError(
            f"Model profile {profile_id}@v{version} is not registered."
        )

    def resolve(
        self,
        profile_id: str,
        task: str,
        policy: Optional[DeploymentPolicy] = None,
        version: Optional[int] = None,
    ) -> ModelProfile:
        """Resolve an approved profile for a task, failing closed.

        Without a version, the highest approved version is used; a newer
        draft or retired version never replaces it, and no other profile id
        is ever substituted.

        Args:
            profile_id: Profile slug.
            task: Task the caller needs.
            policy: Deployment policy; local-only if omitted.
            version: Specific version to pin.

        Returns:
            The approved, permitted profile.

        Raises:
            ModelProfileNotFoundError: Unknown id or version.
            UnapprovedModelProfileError: No approved version.
            ModelProfileTaskMismatchError: Profile serves another task.
            RemoteModelNotPermittedError: Remote use not allowed.
        """
        active_policy = policy or DeploymentPolicy()
        if version is not None:
            profile = self.get(profile_id, version)
            if not profile.is_approved:
                raise UnapprovedModelProfileError(
                    f"Model profile {profile.key} is {profile.status}, "
                    "not approved."
                )
        else:
            approved = [
                p for p in self._versions(profile_id) if p.is_approved
            ]
            if not approved:
                raise UnapprovedModelProfileError(
                    f"Model profile {profile_id!r} has no approved version."
                )
            profile = approved[-1]

        if profile.task != task:
            raise ModelProfileTaskMismatchError(
                f"Model profile {profile.key} serves {profile.task!r}, "
                f"not {task!r}."
            )
        if not active_policy.permits(profile):
            raise RemoteModelNotPermittedError(
                f"Remote model profile {profile.key} (provider "
                f"{profile.provider!r}) is not permitted by deployment policy."
            )
        return profile

    def _transition(
        self, profile_id: str, version: int, target: str
    ) -> ModelProfile:
        """Move a profile version to a new lifecycle status."""
        profile = self.get(profile_id, version)
        if target not in _TRANSITIONS[profile.status]:
            raise ProfileLifecycleError(
                f"Cannot move model profile {profile.key} from "
                f"{profile.status!r} to {target!r}."
            )
        updated = profile.model_copy(update={"status": target})
        self._profiles[(profile_id, version)] = updated
        return updated

    def approve(self, profile_id: str, version: int) -> ModelProfile:
        """Approve a draft profile version.

        Args:
            profile_id: Profile slug.
            version: Version to approve.

        Returns:
            The approved profile.

        Raises:
            ProfileLifecycleError: If the version is not a draft.
        """
        return self._transition(profile_id, version, "approved")

    def retire(self, profile_id: str, version: int) -> ModelProfile:
        """Retire a draft or approved profile version.

        Args:
            profile_id: Profile slug.
            version: Version to retire.

        Returns:
            The retired profile.

        Raises:
            ProfileLifecycleError: If the version is already retired.
        """
        return self._transition(profile_id, version, "retired")

    def list_profiles(
        self,
        task: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[ModelProfile]:
        """List profiles sorted by id and version.

        Args:
            task: Only profiles serving this task.
            status: Only profiles in this status.

        Returns:
            Matching profiles.
        """
        profiles = sorted(
            self._profiles.values(), key=lambda p: (p.profile_id, p.version)
        )
        return [
            p
            for p in profiles
            if (task is None or p.task == task)
            and (status is None or p.status == status)
        ]
