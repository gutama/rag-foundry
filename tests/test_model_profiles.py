"""Tests for approved model profiles and deployment policy (ADR-0006)."""

import pytest
from pydantic import ValidationError

from rag_foundry.generation.profiles import (
    DeploymentPolicy,
    ModelProfile,
    ModelProfileError,
    ModelProfileNotFoundError,
    ModelProfileRegistry,
    ModelProfileTaskMismatchError,
    ProfileLifecycleError,
    RemoteModelNotPermittedError,
    UnapprovedModelProfileError,
)


def _profile(**overrides) -> ModelProfile:
    """Build a valid approved local chat profile with optional overrides."""
    fields = {
        "profile_id": "balanced-local",
        "version": 1,
        "task": "chat_generation",
        "provider": "ollama",
        "model": "llama3.1:8b",
        "revision": "sha256:abc",
        "endpoint": "http://localhost:11434",
        "inference_settings": {"temperature": 0.0, "max_tokens": 512},
        "data_handling_class": "confidential",
        "deployment": "local",
        "status": "approved",
    }
    fields.update(overrides)
    return ModelProfile(**fields)


class TestModelProfile:
    """ModelProfile validation rules."""

    def test_valid_profile_exposes_key(self) -> None:
        profile = _profile()
        assert profile.key == "balanced-local@v1"
        assert profile.is_approved is True

    def test_profile_is_immutable(self) -> None:
        profile = _profile()
        with pytest.raises(ValidationError):
            profile.model = "other"  # type: ignore[misc]

    @pytest.mark.parametrize(
        "field,value",
        [
            ("profile_id", "Bad Id"),
            ("profile_id", ""),
            ("provider", "Ollama Server"),
            ("model", "   "),
            ("version", 0),
            ("task", "free_form"),
            ("deployment", "hybrid"),
            ("status", "active"),
            ("data_handling_class", "secret"),
        ],
    )
    def test_invalid_fields_rejected(self, field: str, value: object) -> None:
        with pytest.raises(ValidationError):
            _profile(**{field: value})

    def test_inference_settings_must_be_json_scalars(self) -> None:
        with pytest.raises(ValidationError, match="inference setting"):
            _profile(inference_settings={"temperature": object()})

    def test_inference_settings_allow_string_lists(self) -> None:
        profile = _profile(inference_settings={"stop": ["</answer>"]})
        assert profile.inference_settings["stop"] == ["</answer>"]

    def test_endpoint_must_be_http_url(self) -> None:
        with pytest.raises(ValidationError, match="endpoint"):
            _profile(endpoint="ftp://models.internal")

    @pytest.mark.parametrize(
        "profile_class,data_class,allowed",
        [
            ("confidential", "public", True),
            ("confidential", "internal", True),
            ("confidential", "confidential", True),
            ("confidential", "restricted", False),
            ("public", "internal", False),
            ("restricted", "restricted", True),
        ],
    )
    def test_permits_data_by_classification_rank(
        self, profile_class: str, data_class: str, allowed: bool
    ) -> None:
        profile = _profile(data_handling_class=profile_class)
        assert profile.permits_data(data_class) is allowed

    def test_permits_data_rejects_unknown_classification(self) -> None:
        with pytest.raises(ValueError, match="classification"):
            _profile().permits_data("top-secret")


class TestDeploymentPolicy:
    """DeploymentPolicy remote-use rules."""

    def test_default_policy_is_local_only(self) -> None:
        policy = DeploymentPolicy()
        assert policy.allow_remote is False
        assert policy.permits(_profile()) is True
        assert policy.permits(_profile(deployment="remote")) is False

    def test_remote_requires_explicit_provider_allowlist(self) -> None:
        remote = _profile(deployment="remote", provider="openai")
        assert DeploymentPolicy(allow_remote=True).permits(remote) is False
        policy = DeploymentPolicy(
            allow_remote=True, allowed_remote_providers=("openai",)
        )
        assert policy.permits(remote) is True

    def test_allowlist_without_allow_remote_still_refuses(self) -> None:
        remote = _profile(deployment="remote", provider="openai")
        policy = DeploymentPolicy(allowed_remote_providers=("openai",))
        assert policy.permits(remote) is False


class TestModelProfileRegistry:
    """Registration, lifecycle and fail-closed resolution."""

    def test_register_and_get_latest_version(self) -> None:
        registry = ModelProfileRegistry(
            [_profile(version=1), _profile(version=2, model="llama3.2")]
        )
        assert registry.get("balanced-local").version == 2
        assert registry.get("balanced-local", version=1).version == 1

    def test_duplicate_registration_rejected(self) -> None:
        registry = ModelProfileRegistry([_profile()])
        with pytest.raises(ModelProfileError, match="already registered"):
            registry.register(_profile())

    def test_unknown_profile_fails_closed(self) -> None:
        registry = ModelProfileRegistry()
        with pytest.raises(ModelProfileNotFoundError):
            registry.get("missing")
        with pytest.raises(ModelProfileNotFoundError):
            registry.resolve("missing", task="chat_generation")

    def test_unknown_version_fails_closed(self) -> None:
        registry = ModelProfileRegistry([_profile()])
        with pytest.raises(ModelProfileNotFoundError):
            registry.get("balanced-local", version=7)

    @pytest.mark.parametrize("status", ["draft", "retired"])
    def test_unapproved_profile_fails_closed(self, status: str) -> None:
        registry = ModelProfileRegistry([_profile(status=status)])
        with pytest.raises(UnapprovedModelProfileError):
            registry.resolve("balanced-local", task="chat_generation")
        with pytest.raises(UnapprovedModelProfileError):
            registry.resolve(
                "balanced-local", task="chat_generation", version=1
            )

    def test_resolve_picks_highest_approved_version(self) -> None:
        registry = ModelProfileRegistry(
            [
                _profile(version=1),
                _profile(version=2, model="llama3.2"),
                _profile(version=3, model="next", status="draft"),
            ]
        )
        resolved = registry.resolve("balanced-local", task="chat_generation")
        assert resolved.version == 2

    def test_resolve_refuses_task_mismatch(self) -> None:
        registry = ModelProfileRegistry([_profile(task="embedding")])
        with pytest.raises(ModelProfileTaskMismatchError):
            registry.resolve("balanced-local", task="chat_generation")

    def test_resolve_refuses_remote_without_policy(self) -> None:
        registry = ModelProfileRegistry(
            [_profile(deployment="remote", provider="openai")]
        )
        with pytest.raises(RemoteModelNotPermittedError):
            registry.resolve("balanced-local", task="chat_generation")
        policy = DeploymentPolicy(
            allow_remote=True, allowed_remote_providers=("openai",)
        )
        resolved = registry.resolve(
            "balanced-local", task="chat_generation", policy=policy
        )
        assert resolved.deployment == "remote"

    def test_lifecycle_transitions(self) -> None:
        registry = ModelProfileRegistry([_profile(status="draft")])
        approved = registry.approve("balanced-local", 1)
        assert approved.status == "approved"
        assert registry.get("balanced-local").status == "approved"
        retired = registry.retire("balanced-local", 1)
        assert retired.status == "retired"
        with pytest.raises(ProfileLifecycleError):
            registry.approve("balanced-local", 1)
        with pytest.raises(ProfileLifecycleError):
            registry.retire("balanced-local", 1)

    def test_draft_may_be_retired_directly(self) -> None:
        registry = ModelProfileRegistry([_profile(status="draft")])
        assert registry.retire("balanced-local", 1).status == "retired"

    def test_approving_approved_profile_is_rejected(self) -> None:
        registry = ModelProfileRegistry([_profile()])
        with pytest.raises(ProfileLifecycleError):
            registry.approve("balanced-local", 1)

    def test_list_profiles_filters_and_sorts(self) -> None:
        registry = ModelProfileRegistry(
            [
                _profile(profile_id="z-local", version=1),
                _profile(profile_id="a-embed", task="embedding"),
                _profile(profile_id="z-local", version=2, status="draft"),
            ]
        )
        keys = [p.key for p in registry.list_profiles()]
        assert keys == ["a-embed@v1", "z-local@v1", "z-local@v2"]
        chat = registry.list_profiles(task="chat_generation")
        assert [p.key for p in chat] == ["z-local@v1", "z-local@v2"]
        drafts = registry.list_profiles(status="draft")
        assert [p.key for p in drafts] == ["z-local@v2"]

    def test_errors_share_base_class(self) -> None:
        for error in (
            ModelProfileNotFoundError,
            UnapprovedModelProfileError,
            ModelProfileTaskMismatchError,
            RemoteModelNotPermittedError,
            ProfileLifecycleError,
        ):
            assert issubclass(error, ModelProfileError)
