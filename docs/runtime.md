# Runtime and gRPC contract

Step containers implement the `ContainerService` proto from
`syntara-plugin-contracts` and expose a gRPC server on port 50051. The Python
and Bash script images use runtime ABI `syntara.container/v1alpha2`; the HTTP
Request image still uses `syntara.container/v1alpha1`. Each server can serve
multiple concurrent invocations.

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
cannot use the HTTP bearer credential path. Large integers and null values are
preserved by the JSON encoding.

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
static identity on Health. That listing is not the compiled revision. Cutover
validation uses the digest from the registration manifest once the image runs
the SDK server path.

## Connections and TLS

The script Python and Bash images listen on `0.0.0.0:50051` and require mutual
TLS. The Execution Plane mounts the per-attempt workload certificate, private
key, and client CA under `/run/secrets/runtime-grpc/`, then supplies their paths
through `SYNTARA_RUNTIME_GRPC_TLS_CERT`, `SYNTARA_RUNTIME_GRPC_TLS_KEY`, and
`SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA`. The listener refuses to start if any file
is missing and requires clients to present a certificate signed by that CA.
This mTLS setup currently applies to the Python and Bash script images; the
HTTP Request image still uses the older plaintext listener.

When running a script image outside the Execution Plane, mount equivalent TLS
files at those paths and connect with a client certificate signed by the
configured client CA. The plain `podman run -p 50051:50051 ...` command alone is
not sufficient to start either script image.

## Failure results

Steps raise `StepFailure` for deliberate, controlled failures. The runtime sends these
as a `Result` with a nonzero `status_code` and structured `error_result_json`. The
`Failure` event is reserved for runtime or protocol failures.

| Code | Category | Meaning | Retryable |
| --- | --- | --- | --- |
| `REMOTE_REJECTED` | `BUSINESS` | Script non-zero exit; HTTP 4xx | No |
| `UPSTREAM_TRANSIENT` | `DEPENDENCY` | HTTP 429/502/503/504; network error | Yes |
| `TIMEOUT` | `TIMEOUT` | Script or HTTP request timed out | Yes |
| `POLICY_DENIED` | `POLICY` | SSRF validation blocked the URL | No |
| `CANCELLED` | `CANCELLED` | Invocation cancelled; script process group or HTTP I/O stopped | No |
| `INVALID_INPUT` | `VALIDATION` | Input failed Pydantic model validation | No |

## Building and running locally

Build workload images through the SDK with
`make node-images CONTAINER_ENGINE=podman TAG=local-test`. A standalone Python or
Bash image must also be given the server cert, server key, and client CA at
`/run/secrets/runtime-grpc/`; connect with a gRPC client certificate trusted by
that CA and the `syntara-plugin-contracts` proto (`container.proto`). In the
Execution Plane, the per-attempt Secret provides these files automatically.
