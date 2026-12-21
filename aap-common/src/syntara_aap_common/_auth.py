"""Resolve the AAP endpoint, TLS settings, and credential in one place."""

from __future__ import annotations

import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from syntara_plugin.runtime import ContainerInvocationError, FailureCode

AAP_CREDENTIAL_NAME = "syntara.aap.auth"
AAP_ENDPOINT_CONTEXT_KEY = "aapEndpoint"
AAP_VERIFY_SSL_CONTEXT_KEY = "aapVerifySsl"
AAP_CA_CERTIFICATE_CONTEXT_KEY = "aapCaCertificate"


@dataclass(frozen=True)
class AapIntegration:
    base_url: str
    verify_ssl: bool
    ca_certificate: str | None


@dataclass(frozen=True)
class AapResolvedAuth:
    base_url: str
    auth_headers: dict[str, str]
    basic_auth: tuple[str, str] | None
    verify_ssl: bool
    ca_certificate: str | None


def _policy_error(message: str) -> ContainerInvocationError:
    return ContainerInvocationError(
        FailureCode.POLICY_DENIED, message, retryable=False, outcome="not_started"
    )


def validate_aap_endpoint(runtime_context: Mapping[str, Any]) -> str:
    endpoint = runtime_context.get(AAP_ENDPOINT_CONTEXT_KEY)
    if not isinstance(endpoint, str) or not endpoint:
        raise _policy_error("The selected AAP integration endpoint is unavailable.")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError as exc:
        raise _policy_error("The selected AAP integration has an invalid endpoint URL.") from exc
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or port == 0
    ):
        raise _policy_error("The selected AAP integration must use a valid HTTPS base URL.")
    return endpoint.rstrip("/")


def _tls_settings(runtime_context: Mapping[str, Any]) -> tuple[bool, str | None]:
    verify_ssl = runtime_context.get(
        AAP_VERIFY_SSL_CONTEXT_KEY, runtime_context.get("aapVerifySSL", True)
    )
    if not isinstance(verify_ssl, bool):
        raise _policy_error("The selected AAP integration has an invalid TLS setting.")
    ca_certificate = runtime_context.get(
        AAP_CA_CERTIFICATE_CONTEXT_KEY, runtime_context.get("aapCACertificate")
    )
    if ca_certificate is not None and (
        not isinstance(ca_certificate, str)
        or "BEGIN CERTIFICATE" not in ca_certificate
        or not verify_ssl
    ):
        raise _policy_error("The selected AAP integration has an invalid CA certificate.")
    return verify_ssl, ca_certificate


def validate_aap_integration(runtime_context: Mapping[str, Any]) -> AapIntegration:
    base_url = validate_aap_endpoint(runtime_context)
    verify_ssl, ca_certificate = _tls_settings(runtime_context)
    return AapIntegration(base_url, verify_ssl, ca_certificate)


def resolve_aap_auth(
    credential_doc: Mapping[str, Any] | None,
) -> tuple[dict[str, str], tuple[str, str] | None]:
    if not isinstance(credential_doc, Mapping):
        raise _policy_error("The configured AAP credential is unavailable or invalid.")
    fields = credential_doc.get("extra_vars", credential_doc)
    if not isinstance(fields, Mapping):
        raise _policy_error("The configured AAP credential is invalid.")

    token = fields.get("oauth_token", fields.get("aap_oauth_token", fields.get("token")))
    if isinstance(token, str) and token:
        return {"Authorization": f"Bearer {token}"}, None

    username = fields.get("username", fields.get("aap_username"))
    password = fields.get("password", fields.get("aap_password"))
    if isinstance(username, str) and username and isinstance(password, str) and password:
        return {}, (username, password)
    raise _policy_error("The configured AAP credential has no usable authentication fields.")


def resolve_aap_connection(
    integration: AapIntegration, credential_doc: Mapping[str, Any] | None
) -> AapResolvedAuth:
    auth_headers, basic_auth = resolve_aap_auth(credential_doc)
    return AapResolvedAuth(
        base_url=integration.base_url,
        auth_headers=auth_headers,
        basic_auth=basic_auth,
        verify_ssl=integration.verify_ssl,
        ca_certificate=integration.ca_certificate,
    )


def build_http_verify(connection: AapResolvedAuth) -> bool | ssl.SSLContext:
    if not connection.verify_ssl:
        return False
    if not connection.ca_certificate:
        return True
    try:
        context = ssl.create_default_context()
        context.load_verify_locations(cadata=connection.ca_certificate.strip())
        return context
    except (ssl.SSLError, ValueError) as exc:
        raise _policy_error("The selected AAP integration CA certificate is invalid.") from exc
