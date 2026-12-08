# Runtime and gRPC contract

Step containers implement the `ContainerService` proto from
`syntara-plugin-contracts` and expose a gRPC server on port 50051. The Python,
Bash, HTTP Request, AAP Workflow, AO Task Agent, and AAP Job images use runtime
ABI `syntara.container/v1alpha2` and can serve multiple concurrent invocations.

| RPC | Behaviour |
| --- | --- |
| Health | Reports readiness and the ABI version; lists registered step revision IDs |
| Execute | Bidirectional stream: the client opens with a `start` request and may answer credential requests; the server sends zero or more `Progress` events and exactly one `Result` or `Failure` |
| Cancel | Requests cooperative cancellation of an active invocation |

Inputs arrive as JSON bytes (`inputs_json`). Runtime context (e.g.
`outputSchemaDigest`) is carried in `runtime_context_json`; it must not contain
credentials. A trusted host may provide selected-integration metadata needed by a
step. For credentialed HTTP requests, the host must set `httpEndpoint` to the
selected integration's HTTPS base origin. The HTTP step rejects credentialed
requests before reading the credential if this value is missing, malformed, or
does not match the request origin. Hosts that do not yet supply `httpEndpoint`
cannot use the HTTP bearer credential path. For Python script output, `stdout_json`
contains a parsed value only when it is supported by canonical JSON; `null` or an
unsupported value leaves `stdout_json` null while preserving the captured text in
`stdout` (subject to the output limits).

The AAP job template step reads `aapEndpoint`, `aapVerifySsl`, and optional
`aapCaCertificate` from trusted runtime context. The endpoint must be the
selected integration's HTTPS base URL. Authentication is read through the
declared `syntara.aap.auth` credential recipe; tokens and passwords stay out of
workflow inputs and runtime context. The AAP Job step accepts the earlier
`aapVerifySSL` and `aapCACertificate` keys for compatibility.

Credentials are exchanged on the Execute stream; the request itself carries none
(the pre-a4 `credential_file_paths_json` field is reserved). When a step declares
credentials, the server sends a `credential_request` naming the declared recipe,
and the client answers with a `credential_response` holding either a JSON document
or a `CREDENTIAL_ERROR_*` outcome. The response is sensitive and never appears as
an execution event. A client may close its send stream; the invocation continues,
but pending and future credential reads fail. Any other client message before the
terminal event cancels the invocation with a terminal `CANCELLED` failure.

## Step identity and revision

Each step has a static identity `namespace.plugin.step`
(for example `syntara.script-python.script-python`), taken from plugin metadata
and the Action `metadata.name`. The target version is not appended to that identity.

Health and Execute use the compiled revision: the `sha256:` digest of the compiled
release. Both require that exact digest. The static identity is not a revision,
and `*` is not an Execute value.

Images that still register through `step_registry_from_bindings` advertise the
static identity on Health. That listing is not the compiled revision. The AO
Task Agent and AAP Job images use the SDK runtime server with the Execution
Plane's resolved binding; the SDK validates each binding against the image
registration manifest and advertises the compiled revision. Script, HTTP
Request, and AAP Workflow images still use `step_registry_from_bindings` until
they migrate to this resolved-revision path.

## Connections and TLS

All workload images listen on `0.0.0.0:50051` and require mutual TLS. The SDK
runtime server and the legacy `runtime-common` listener read the same TLS
configuration. The Execution Plane mounts the per-attempt workload certificate,
private key, and client CA under `/run/secrets/runtime-grpc/`, then supplies
their paths through
`SYNTARA_RUNTIME_GRPC_TLS_CERT`, `SYNTARA_RUNTIME_GRPC_TLS_KEY`, and
`SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA`. The shared listener refuses to start if
any file is missing and requires clients to present a certificate signed by
that CA. None of the workload images falls back to plaintext gRPC.

When running any of these images outside the Execution Plane, mount equivalent
TLS files at those paths and connect with a client certificate signed by the
configured client CA. The plain `podman run -p 50051:50051 ...` command alone is
not sufficient to start the runtime.

## Failure results

Steps raise `StepFailure` for deliberate, controlled failures. The runtime sends
these as a `Result` with a nonzero `status_code` and structured `error_result_json`.
The `error_result_json.code` field uses the SDK's structured `ErrorCode` enum. Its
supported values are `INVALID_INPUT`, `VALIDATION_FAILED`, `MISCONFIGURATION`,
`UNSUPPORTED`, `AUTHENTICATION_FAILED`, `AUTHORIZATION_FAILED`,
`BUSINESS_RULE_FAILED`, `DEPENDENCY_FAILED`, `RATE_LIMITED`,
`RESOURCE_EXHAUSTED`, `NOT_FOUND`, `TIMEOUT_EXCEEDED`, `CANCELLED`,
`POLICY_DENIED`, `CONTRACT_VIOLATION`, `INTERNAL_ERROR`, and `UNKNOWN`.

`FailureCode` is a separate enum for runtime and transport outcomes. Values such
as `REMOTE_REJECTED`, `UPSTREAM_TRANSIENT`, and `TIMEOUT` must not be used as
structured `ErrorResult` codes. The step implementations map those outcomes to
supported structured codes; for example, `TIMEOUT` maps to `TIMEOUT_EXCEEDED`.
The `Failure` event remains reserved for runtime or protocol failures.

| Structured `ErrorCode` | Category | Meaning | Retryable |


| --- | --- | --- | --- |
| `BUSINESS_RULE_FAILED` | `business` | Script non-zero exit; HTTP 4xx | No |
| `DEPENDENCY_FAILED` | `dependency` | HTTP 429/502/503/504; network error | Yes |
| `RESOURCE_EXHAUSTED` | `dependency` | Step server admission limit reached | Yes |
| `TIMEOUT_EXCEEDED` | `timeout` | Script or HTTP request timed out | Yes |
| `POLICY_DENIED` | `policy` | SSRF validation blocked the URL | No |
| `CANCELLED` | `cancelled` | Step execution was cancelled | No |
| `INVALID_INPUT` | `validation` | Input failed schema or model validation | No |

## Building and running locally

Build workload images through the SDK with
`make node-images CONTAINER_ENGINE=podman TAG=local-test`. For local execution,
each image must be given the server cert, server key, and client CA at
`/run/secrets/runtime-grpc/`; connect with a gRPC client certificate trusted by
that CA and the `syntara-plugin-contracts` proto (`container.proto`). In the
Execution Plane, the per-attempt Secret provides these files automatically.

Failed scripts return `BUSINESS_RULE_FAILED` with `return_code`, `stdout`, and
`stderr`. Logs are truncated at valid UTF-8 boundaries when the complete canonical
error JSON exceeds 1,048,576 bytes, including metadata and the truncation notice.
Consumers must preserve these fields in downstream error mapping.
