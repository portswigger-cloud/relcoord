# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2026 PortSwigger Ltd
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt import PyJWK
from jwt.algorithms import ECAlgorithm, RSAAlgorithm
from starlette.testclient import TestClient

from relcoord.app import BearerTokenValidator, NoopChangeProcessor, create_app
from relcoord.auth import (
    ENDPOINTS,
    SIGNING_KEY_CACHE_TTL_SECONDS,
    AuthError,
    RoleConfig,
    TokenValidator,
    _SigningKeyCache,
    extract_bearer_token,
)
from relcoord.in_memory_store import InMemoryImageInfoStore


@pytest.fixture(scope="module")
def rsa_key_pair() -> tuple[rsa.RSAPrivateKey, rsa.RSAPublicKey]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key, private_key.public_key()


@pytest.fixture(scope="module")
def private_pem(rsa_key_pair: tuple[rsa.RSAPrivateKey, rsa.RSAPublicKey]) -> str:
    private_key, _ = rsa_key_pair
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


@pytest.fixture(scope="module")
def signing_key(
    rsa_key_pair: tuple[rsa.RSAPrivateKey, rsa.RSAPublicKey],
) -> PyJWK:
    _, public_key = rsa_key_pair
    jwk_dict = json.loads(RSAAlgorithm.to_jwk(public_key))
    return PyJWK(jwk_dict, algorithm="RS256")


def _make_token(
    private_pem: str,
    *,
    algorithm: str = "RS256",
    issuer: str = "https://issuer.example.com",
    audience: str = "relcoord",
    subject: str = "system:serviceaccount:default:default",
    extra: dict[str, object] | None = None,
    expires_in: int = 300,
    key_id: str | None = None,
) -> str:
    now = int(time.time())
    payload: dict[str, object] = {
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "exp": now + expires_in,
        "sub": subject,
    }
    if extra:
        payload.update(extra)
    headers = {"kid": key_id} if key_id is not None else None
    return jwt.encode(payload, private_pem, algorithm=algorithm, headers=headers)


def _role(
    *,
    name: str = "default",
    audience: str = "relcoord",
    issuer: str = "https://issuer.example.com",
    claims: dict[str, str] | None = None,
    allow_system: bool = False,
    outputs: tuple[str, ...] = (),
    namespace: str | None = None,
    endpoints: tuple[str, ...] | None = None,
) -> RoleConfig:
    return RoleConfig(
        name=name,
        audience=audience,
        issuer=issuer,
        jwks_uri="https://issuer.example.com/.well-known/jwks.json",
        claims=claims or {"sub": "system:serviceaccount:default:default"},
        allow_system=allow_system,
        outputs=outputs,
        namespace=namespace,
        endpoints=endpoints,
    )


def _make_validator(roles: list[RoleConfig], signing_key: PyJWK) -> TokenValidator:
    """Build a TokenValidator with JWKS fetching mocked out."""
    with patch("relcoord.auth.PyJWKClient") as mock_cls:
        mock_client = MagicMock()
        mock_client.get_signing_key_from_jwt.return_value = signing_key
        mock_cls.return_value = mock_client
        return TokenValidator(roles)


def test_extract_bearer_token_rejects_missing_header() -> None:
    with pytest.raises(AuthError):
        extract_bearer_token(None)


def test_extract_bearer_token_requires_bearer_scheme() -> None:
    with pytest.raises(AuthError):
        extract_bearer_token("Basic abc")


def test_extract_bearer_token_rejects_empty() -> None:
    with pytest.raises(AuthError):
        extract_bearer_token("Bearer    ")


def test_extract_bearer_token_scheme_is_case_insensitive() -> None:
    assert extract_bearer_token("bearer abc") == "abc"
    assert extract_bearer_token("BEARER abc") == "abc"
    assert extract_bearer_token("BeArEr abc") == "abc"


def test_validator_accepts_token(private_pem: str, signing_key: PyJWK) -> None:
    validator = _make_validator([_role()], signing_key)
    token = _make_token(private_pem)

    claims = validator.validate(token)

    assert claims.role == "default"
    assert claims.subject == "system:serviceaccount:default:default"
    assert claims.allow_system is False


def test_validator_exposes_allow_system_from_role(
    private_pem: str, signing_key: PyJWK
) -> None:
    validator = _make_validator([_role(allow_system=True)], signing_key)
    token = _make_token(private_pem)

    claims = validator.validate(token)

    assert claims.allow_system is True


def test_validator_exposes_outputs_from_role(
    private_pem: str, signing_key: PyJWK
) -> None:
    validator = _make_validator([_role(outputs=("observability-prod",))], signing_key)
    token = _make_token(private_pem)

    claims = validator.validate(token)

    assert claims.outputs == ("observability-prod",)


def test_validator_reports_no_outputs_for_an_unrestricted_role(
    private_pem: str, signing_key: PyJWK
) -> None:
    validator = _make_validator([_role()], signing_key)
    token = _make_token(private_pem)

    claims = validator.validate(token)

    assert claims.outputs == ()


def test_validator_exposes_namespace_from_role(
    private_pem: str, signing_key: PyJWK
) -> None:
    validator = _make_validator([_role(namespace="auth")], signing_key)
    token = _make_token(private_pem)

    claims = validator.validate(token)

    assert claims.namespace == "auth"


def _role_mapping(**extra: object) -> dict[str, object]:
    return {
        "name": "x",
        "audience": "relcoord",
        "issuer": "https://issuer.example.com",
        **extra,
    }


def test_role_config_parses_a_single_output_as_a_one_element_tuple() -> None:
    role = RoleConfig.from_mapping(_role_mapping(output="observability-prod"))

    assert role.outputs == ("observability-prod",)


def test_role_config_parses_an_outputs_list() -> None:
    role = RoleConfig.from_mapping(
        _role_mapping(outputs=["observability-prod", "platform-dev"])
    )

    assert role.outputs == ("observability-prod", "platform-dev")


def test_role_config_defaults_to_no_outputs() -> None:
    assert RoleConfig.from_mapping(_role_mapping()).outputs == ()


def test_role_config_rejects_both_output_and_outputs() -> None:
    with pytest.raises(ValueError, match="either output or outputs, not both"):
        RoleConfig.from_mapping(
            _role_mapping(output="a", outputs=["a"]),
        )


def test_role_config_rejects_an_empty_outputs_list() -> None:
    """An empty list is not "every output"; leaving the field out is."""
    with pytest.raises(ValueError, match="must name at least one output"):
        RoleConfig.from_mapping(_role_mapping(outputs=[]))


def test_role_config_rejects_a_repeated_output() -> None:
    with pytest.raises(ValueError, match="names output 'a' twice"):
        RoleConfig.from_mapping(_role_mapping(outputs=["a", "a"]))


def test_role_config_rejects_a_non_string_output() -> None:
    with pytest.raises(ValueError, match="output must be a non-empty string"):
        RoleConfig.from_mapping(_role_mapping(output=""))


def test_role_config_rejects_outputs_that_are_not_a_list() -> None:
    with pytest.raises(TypeError, match="outputs must be an array of strings"):
        RoleConfig.from_mapping(_role_mapping(outputs="observability-prod"))


def test_role_config_from_mapping_parses_allow_system() -> None:
    role = RoleConfig.from_mapping(
        {
            "name": "system",
            "audience": "relcoord",
            "issuer": "https://issuer.example.com",
            "allow_system": True,
        }
    )

    assert role.allow_system is True


def test_role_config_from_mapping_defaults_allow_system_to_false() -> None:
    role = RoleConfig.from_mapping(
        {
            "name": "default",
            "audience": "relcoord",
            "issuer": "https://issuer.example.com",
        }
    )

    assert role.allow_system is False


def test_role_config_from_mapping_rejects_non_boolean_allow_system() -> None:
    with pytest.raises(TypeError, match="allow_system must be a boolean"):
        RoleConfig.from_mapping(
            {
                "name": "default",
                "audience": "relcoord",
                "issuer": "https://issuer.example.com",
                "allow_system": "true",
            }
        )


def test_validator_ignores_configured_algorithms() -> None:
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    signing_key = PyJWK(json.loads(ECAlgorithm.to_jwk(private_key.public_key())))
    role = RoleConfig.from_mapping(
        {
            "name": "default",
            "audience": "relcoord",
            "issuer": "https://issuer.example.com",
            "jwks-uri": "https://issuer.example.com/.well-known/jwks.json",
            "algorithms": ["RS256"],
            "claims": {"sub": "system:serviceaccount:default:default"},
        }
    )
    validator = _make_validator([role], signing_key)

    claims = validator.validate(_make_token(private_pem, algorithm="ES256"))

    assert claims.role == "default"


def test_validator_discovers_jwks_uri_from_issuer(signing_key: PyJWK) -> None:
    role = RoleConfig(
        name="default",
        audience="relcoord",
        issuer="https://issuer.example.com/",
    )
    with (
        patch("relcoord.auth.httpx.get") as mock_get,
        patch("relcoord.auth.PyJWKClient") as mock_jwks_client,
    ):
        mock_get.return_value = httpx.Response(
            200,
            json={"jwks_uri": "https://issuer.example.com/keys"},
            request=httpx.Request(
                "GET",
                "https://issuer.example.com/.well-known/openid-configuration",
            ),
        )
        mock_client = MagicMock()
        mock_client.get_signing_key_from_jwt.return_value = signing_key
        mock_jwks_client.return_value = mock_client

        TokenValidator([role])

    mock_get.assert_called_once_with(
        "https://issuer.example.com/.well-known/openid-configuration",
        timeout=10.0,
    )
    mock_jwks_client.assert_called_once_with(
        "https://issuer.example.com/keys", cache_keys=False
    )


def test_validator_builds_one_jwks_client_per_issuer(signing_key: PyJWK) -> None:
    with patch("relcoord.auth.PyJWKClient") as mock_jwks_client:
        mock_client = MagicMock()
        mock_client.get_signing_key_from_jwt.return_value = signing_key
        mock_jwks_client.return_value = mock_client

        TokenValidator(
            [
                _role(name="a", claims={"sub": "no-match"}),
                _role(
                    name="b",
                    claims={"sub": "system:serviceaccount:default:default"},
                ),
            ]
        )

    mock_jwks_client.assert_called_once_with(
        "https://issuer.example.com/.well-known/jwks.json", cache_keys=False
    )


def test_validator_uses_only_client_for_token_issuer(
    private_pem: str, signing_key: PyJWK
) -> None:
    issuer_a_client = MagicMock()
    issuer_b_client = MagicMock()
    issuer_b_client.get_signing_key_from_jwt.return_value = signing_key
    token = _make_token(private_pem, issuer="https://issuer-b.example.com")

    with patch("relcoord.auth.PyJWKClient") as mock_jwks_client:
        mock_jwks_client.side_effect = [issuer_a_client, issuer_b_client]
        validator = TokenValidator(
            [
                RoleConfig(
                    name="a",
                    audience="relcoord",
                    issuer="https://issuer-a.example.com",
                    jwks_uri="https://issuer-a.example.com/keys",
                    claims={"sub": "system:serviceaccount:default:default"},
                ),
                RoleConfig(
                    name="b",
                    audience="relcoord",
                    issuer="https://issuer-b.example.com",
                    jwks_uri="https://issuer-b.example.com/keys",
                    claims={"sub": "system:serviceaccount:default:default"},
                ),
            ]
        )

    claims = validator.validate(token)

    assert claims.role == "b"
    issuer_a_client.get_signing_key_from_jwt.assert_not_called()
    issuer_b_client.get_signing_key_from_jwt.assert_called_once_with(token)


def test_validator_reuses_cached_signing_key_for_token_key_id(
    private_pem: str, signing_key: PyJWK
) -> None:
    token = _make_token(private_pem, key_id="key-1")
    with patch("relcoord.auth.PyJWKClient") as mock_cls:
        mock_client = MagicMock()
        mock_client.get_signing_key_from_jwt.return_value = signing_key
        mock_cls.return_value = mock_client
        validator = TokenValidator([_role()])

    validator.validate(token)
    validator.validate(token)

    mock_client.get_signing_key_from_jwt.assert_called_once_with(token)


def test_signing_key_cache_expires_after_ttl(signing_key: PyJWK) -> None:
    cache = _SigningKeyCache(max_size=2, ttl_seconds=SIGNING_KEY_CACHE_TTL_SECONDS)

    with patch("relcoord.auth.time.monotonic", return_value=10.0):
        cache.set(("issuer", "key-1", "RS256"), signing_key)

    with patch("relcoord.auth.time.monotonic", return_value=3609.0):
        assert cache.get(("issuer", "key-1", "RS256")) is signing_key

    with patch("relcoord.auth.time.monotonic", return_value=3611.0):
        assert cache.get(("issuer", "key-1", "RS256")) is None


def test_signing_key_cache_evicts_least_recently_used(signing_key: PyJWK) -> None:
    cache = _SigningKeyCache(max_size=2)
    first = ("issuer", "key-1", "RS256")
    second = ("issuer", "key-2", "RS256")
    third = ("issuer", "key-3", "RS256")

    cache.set(first, signing_key)
    cache.set(second, signing_key)
    assert cache.get(first) is signing_key

    cache.set(third, signing_key)

    assert cache.get(first) is signing_key
    assert cache.get(second) is None
    assert cache.get(third) is signing_key


def test_validator_uses_kubernetes_service_account_for_issuer_discovery(
    tmp_path: Path, signing_key: PyJWK
) -> None:
    ca_cert = tmp_path / "ca.crt"
    token = tmp_path / "token"
    ca_cert.write_text("ca certificate")
    token.write_text("local-kubernetes-token\n")
    role = RoleConfig(
        name="default",
        audience="relcoord",
        issuer="https://kubernetes.default.svc",
    )

    with (
        patch("relcoord.auth.KUBERNETES_CA_CERT_PATH", ca_cert),
        patch("relcoord.auth.KUBERNETES_TOKEN_PATH", token),
        patch("relcoord.auth.httpx.get") as mock_get,
        patch("relcoord.auth.PyJWKClient") as mock_jwks_client,
    ):
        mock_get.return_value = httpx.Response(
            200,
            json={"jwks_uri": "https://kubernetes.default.svc/openid/v1/jwks"},
            request=httpx.Request(
                "GET",
                "https://kubernetes.default.svc/.well-known/openid-configuration",
            ),
        )
        mock_client = MagicMock()
        mock_client.get_signing_key_from_jwt.return_value = signing_key
        mock_jwks_client.return_value = mock_client

        TokenValidator([role])

    mock_get.assert_called_once_with(
        "https://kubernetes.default.svc/.well-known/openid-configuration",
        timeout=10.0,
        verify=ca_cert,
        headers={"Authorization": "Bearer local-kubernetes-token"},
    )


def test_validator_rejects_wrong_audience(private_pem: str, signing_key: PyJWK) -> None:
    validator = _make_validator([_role()], signing_key)
    token = _make_token(private_pem, audience="other")

    with pytest.raises(AuthError):
        validator.validate(token)


def test_validator_logs_wrong_audience(
    private_pem: str, signing_key: PyJWK, caplog: pytest.LogCaptureFixture
) -> None:
    validator = _make_validator([_role()], signing_key)
    token = _make_token(private_pem, audience="other")

    with (
        caplog.at_level(logging.WARNING, logger="relcoord.auth"),
        pytest.raises(AuthError),
    ):
        validator.validate(token)

    assert "audience validation failed" in caplog.text
    assert "aud='other'" in caplog.text


def test_validator_logs_signature_validation_failure(
    signing_key: PyJWK, caplog: pytest.LogCaptureFixture
) -> None:
    other_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_private_pem = other_private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    validator = _make_validator([_role()], signing_key)

    with (
        caplog.at_level(logging.WARNING, logger="relcoord.auth"),
        pytest.raises(AuthError),
    ):
        validator.validate(_make_token(other_private_pem))

    assert "signature validation failed" in caplog.text


def test_validator_rejects_when_required_claim_missing(
    private_pem: str, signing_key: PyJWK
) -> None:
    validator = _make_validator([_role()], signing_key)
    token = _make_token(private_pem, subject="someone-else")

    with pytest.raises(AuthError):
        validator.validate(token)


def test_validator_tries_each_role(private_pem: str, signing_key: PyJWK) -> None:
    role_a = _role(name="a", claims={"sub": "no-match"})
    role_b = _role(name="b", claims={"sub": "system:serviceaccount:default:default"})
    validator = _make_validator([role_a, role_b], signing_key)

    claims = validator.validate(_make_token(private_pem))

    assert claims.role == "b"


def test_write_endpoint_requires_bearer_token(signing_key: PyJWK) -> None:
    validator = _make_validator([_role()], signing_key)
    client = TestClient(
        create_app(
            InMemoryImageInfoStore(),
            change_processor=NoopChangeProcessor(),
            token_validator=BearerTokenValidator(validator),
        )
    )

    response = client.post(
        "/v1/image-versions",
        json={"image": "registry.example.com/team/api", "version": "1.2.3"},
    )

    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


def test_write_endpoint_accepts_valid_bearer_token(
    private_pem: str, signing_key: PyJWK
) -> None:
    validator = _make_validator([_role()], signing_key)
    client = TestClient(
        create_app(
            InMemoryImageInfoStore(),
            change_processor=NoopChangeProcessor(),
            token_validator=BearerTokenValidator(validator),
        )
    )
    token = _make_token(private_pem)

    response = client.post(
        "/v1/image-versions",
        json={"image": "registry.example.com/team/api", "version": "1.2.3"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 201


def test_change_endpoint_requires_bearer_token(signing_key: PyJWK) -> None:
    validator = _make_validator([_role()], signing_key)
    client = TestClient(
        create_app(
            InMemoryImageInfoStore(),
            change_processor=NoopChangeProcessor(),
            token_validator=BearerTokenValidator(validator),
        )
    )

    response = client.post(
        "/v1/change",
        json={"config_repo": "acme/api", "commit": "abc123"},
    )

    assert response.status_code == 401


def test_read_endpoints_do_not_require_token(signing_key: PyJWK) -> None:
    validator = _make_validator([_role()], signing_key)
    client = TestClient(
        create_app(
            InMemoryImageInfoStore(),
            change_processor=NoopChangeProcessor(),
            token_validator=BearerTokenValidator(validator),
        )
    )

    health = client.get("/healthz")
    latest = client.post(
        "/v1/images/latest",
        json={"images": ["registry.example.com/team/api"]},
    )

    assert health.status_code == 200
    assert latest.status_code == 200


def test_role_config_parses_a_namespace() -> None:
    assert RoleConfig.from_mapping(_role_mapping(namespace="auth")).namespace == "auth"


def test_role_config_defaults_to_no_namespace() -> None:
    assert RoleConfig.from_mapping(_role_mapping()).namespace is None


@pytest.mark.parametrize("namespace", ["Auth", "auth_ns", "-auth", "auth/x", "a" * 64])
def test_role_config_rejects_an_invalid_namespace(namespace: str) -> None:
    with pytest.raises(ValueError, match="not a valid Kubernetes namespace name"):
        RoleConfig.from_mapping(_role_mapping(namespace=namespace))


@pytest.mark.parametrize("namespace", ["system", "owners"])
def test_role_config_rejects_a_reserved_namespace(namespace: str) -> None:
    with pytest.raises(ValueError, match="reserved by manifest-builder"):
        RoleConfig.from_mapping(_role_mapping(namespace=namespace))


# Roles are scoped to the endpoints they may call


def test_role_config_parses_allowed_endpoints() -> None:
    role = RoleConfig.from_mapping(
        _role_mapping(**{"allowed-endpoints": ["diffcomment", "image-versions"]})
    )

    assert role.endpoints == ("diffcomment", "image-versions")


def test_role_config_parses_allowed_endpoints_with_an_underscore() -> None:
    role = RoleConfig.from_mapping(_role_mapping(allowed_endpoints=["change"]))

    assert role.endpoints == ("change",)


def test_role_config_without_allowed_endpoints_may_call_every_one_but_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="relcoord.auth"):
        role = RoleConfig.from_mapping(_role_mapping())

    assert role.endpoints is None
    assert "role 'x' sets no allowed-endpoints" in caplog.text
    assert "deprecated" in caplog.text


def test_role_config_with_allowed_endpoints_does_not_warn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="relcoord.auth"):
        RoleConfig.from_mapping(_role_mapping(**{"allowed-endpoints": ["change"]}))

    assert "allowed-endpoints" not in caplog.text


@pytest.mark.parametrize(
    ("value", "error", "message"),
    [
        (["v1/change"], ValueError, "unknown endpoint 'v1/change'"),
        (["changes"], ValueError, "unknown endpoint 'changes'"),
        ([], ValueError, "must name at least one endpoint"),
        (["change", "change"], ValueError, "names endpoint 'change' twice"),
        ([""], ValueError, "must be non-empty strings"),
        ([1], ValueError, "must be non-empty strings"),
        ("change", TypeError, "must be an array of strings"),
    ],
)
def test_role_config_rejects_bad_allowed_endpoints(
    value: object, error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        RoleConfig.from_mapping(_role_mapping(**{"allowed-endpoints": value}))


def test_validator_exposes_endpoints_from_role(
    private_pem: str, signing_key: PyJWK
) -> None:
    validator = _make_validator([_role(endpoints=("diffcomment",))], signing_key)

    claims = validator.validate(_make_token(private_pem))

    assert claims.endpoints == ("diffcomment",)
    assert claims.allows_endpoint("diffcomment")
    assert not claims.allows_endpoint("change")


def test_validator_lets_a_role_without_endpoints_call_every_one(
    private_pem: str, signing_key: PyJWK
) -> None:
    validator = _make_validator([_role()], signing_key)

    claims = validator.validate(_make_token(private_pem))

    assert claims.endpoints is None
    assert all(claims.allows_endpoint(endpoint) for endpoint in ENDPOINTS)


PULL_REQUEST_CLAIMS = {
    "repository": "acme/system",
    "sub": "repo:acme/system:pull_request",
}


def _pull_request_client(
    signing_key: PyJWK, *, endpoints: tuple[str, ...] | None
) -> TestClient:
    """An app whose only role is a pull request's, as system's PR workflows use."""
    role = _role(
        name="system-pr",
        claims=PULL_REQUEST_CLAIMS,
        allow_system=True,
        endpoints=endpoints,
    )
    return TestClient(
        create_app(
            InMemoryImageInfoStore(),
            change_processor=NoopChangeProcessor(),
            token_validator=BearerTokenValidator(_make_validator([role], signing_key)),
        )
    )


def _pull_request_token(private_pem: str, *, ref: str = "refs/pull/7/merge") -> str:
    return _make_token(
        private_pem,
        subject=PULL_REQUEST_CLAIMS["sub"],
        extra={"repository": PULL_REQUEST_CLAIMS["repository"], "ref": ref},
    )


def test_a_diff_only_role_may_not_request_a_change(
    private_pem: str, signing_key: PyJWK
) -> None:
    client = _pull_request_client(signing_key, endpoints=("diffcomment",))

    response = client.post(
        "/v1/change",
        json={"config_repo": "acme/system", "commit": "abc123", "system": True},
        headers={"Authorization": f"Bearer {_pull_request_token(private_pem)}"},
    )

    assert response.status_code == 403
    assert response.json()["error"] == "endpoint_not_allowed"
    assert "/v1/change" in response.json()["message"]


def test_a_diff_only_role_may_not_register_an_image_version(
    private_pem: str, signing_key: PyJWK
) -> None:
    client = _pull_request_client(signing_key, endpoints=("diffcomment",))

    response = client.post(
        "/v1/image-versions",
        json={"image": "registry.example.com/team/api", "version": "1.2.3"},
        headers={"Authorization": f"Bearer {_pull_request_token(private_pem)}"},
    )

    assert response.status_code == 403
    assert response.json()["error"] == "endpoint_not_allowed"


def test_a_diff_only_role_may_request_a_diff(
    private_pem: str, signing_key: PyJWK
) -> None:
    client = _pull_request_client(signing_key, endpoints=("diffcomment",))

    response = client.post(
        "/v1/diffcomment",
        json={"config_repo": "acme/system", "commit": "abc123", "system": True},
        headers={"Authorization": f"Bearer {_pull_request_token(private_pem)}"},
    )

    # Past authentication and authorisation: this app configures no diff processor.
    assert response.status_code == 501
    assert response.json()["error"] == "diffcomment_unavailable"


def test_a_change_from_a_token_for_a_pull_request_ref_is_refused(
    private_pem: str, signing_key: PyJWK
) -> None:
    # A role without allowed-endpoints still may not deploy from a pull request.
    client = _pull_request_client(signing_key, endpoints=None)

    response = client.post(
        "/v1/change",
        json={"config_repo": "acme/system", "commit": "abc123", "system": True},
        headers={"Authorization": f"Bearer {_pull_request_token(private_pem)}"},
    )

    assert response.status_code == 403
    assert response.json()["error"] == "ref_not_allowed"
    assert "refs/pull/7/merge" in response.json()["message"]


@pytest.mark.parametrize(
    ("extra", "status"),
    [
        ({"ref": "refs/heads/main"}, 202),
        ({}, 202),
        ({"ref": "refs/heads/feature"}, 403),
        ({"ref": "refs/tags/v1.0.0"}, 403),
    ],
)
def test_a_change_needs_a_token_for_main_where_the_token_names_a_ref(
    private_pem: str, signing_key: PyJWK, extra: dict[str, object], status: int
) -> None:
    validator = _make_validator([_role(endpoints=("change",))], signing_key)
    client = TestClient(
        create_app(
            InMemoryImageInfoStore(),
            change_processor=NoopChangeProcessor(),
            token_validator=BearerTokenValidator(validator),
        )
    )

    response = client.post(
        "/v1/change",
        json={"config_repo": "acme/api", "commit": "abc123"},
        headers={"Authorization": f"Bearer {_make_token(private_pem, extra=extra)}"},
    )

    assert response.status_code == status


def test_a_role_without_allowed_endpoints_may_still_call_every_endpoint(
    private_pem: str, signing_key: PyJWK
) -> None:
    validator = _make_validator([_role()], signing_key)
    client = TestClient(
        create_app(
            InMemoryImageInfoStore(),
            change_processor=NoopChangeProcessor(),
            token_validator=BearerTokenValidator(validator),
        )
    )
    headers = {"Authorization": f"Bearer {_make_token(private_pem)}"}

    change = client.post(
        "/v1/change", json={"config_repo": "acme/api", "commit": "abc"}, headers=headers
    )
    image = client.post(
        "/v1/image-versions",
        json={"image": "registry.example.com/team/api", "version": "1.2.3"},
        headers=headers,
    )
    diff = client.post(
        "/v1/diffcomment",
        json={"config_repo": "acme/api", "commit": "abc"},
        headers=headers,
    )

    assert (change.status_code, image.status_code, diff.status_code) == (
        202,
        201,
        501,
    )
