# AAP job template step

Launches an Ansible Automation Platform Controller job template, polls until
the job reaches a terminal state, and returns its job details on success. The
step uses the selected AAP integration for the Controller URL and the
`syntara.aap.auth` credential recipe for token or username/password
authentication.

## Inputs

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `job_template_id` | integer | One of ID or name | — | Controller job template ID. Takes precedence over the name. |
| `job_template_name` | string | One of ID or name | — | Job template name, looked up within `organization_name`. |
| `organization_id` / `organizationId` | integer | No | — | Organization ID used for label resolution. |
| `organization_name` | string | For name lookups | — | Organization used to resolve template, inventory, and instance group names. |
| `inventory_id` / `inventory_name` | integer / string | No | — | Inventory override. |
| `extra_vars` | object | No | `{}` | Variables passed to the launch endpoint. |
| `limit`, `tags`, `skip_tags` | string | No | — | Prompt-on-launch options. `tags` maps to AAP's `job_tags`. |
| `labels` | string array | No | — | Labels appended to the template; missing labels are created in the organization (up to 100). |
| `job_credentials` | integer array | No | — | AAP credential IDs passed to the launched job. |
| `credentialNames` | string array | No | — | Reserved compatibility input; current Controller launch uses `job_credentials`. |
| `verbosity` | integer, 0–5 | No | `0` | Ansible verbosity. |
| `job_type` | `run` / `check` | No | — | Job type override. |
| `forks` | integer | No | — | Parallel forks override. |
| `job_slicing` | integer | No | — | Maps to AAP's `job_slice_count`. |
| `diff_mode` | boolean | No | — | Enable diff mode. |
| `execution_environment` | string | No | — | Reserved for a future prompt-on-launch override. |
| `instance_group_id` / `instance_group_name` | integer / string | No | — | Instance group override. |
| `timeout_seconds` | integer, 1–86400 | No | `3600` | Maximum time spent polling the running job. |

## Outputs

| Field | Type | Description |
| --- | --- | --- |
| `job_id` | integer | Controller job ID. |
| `job_url` | string | Controller output page for the playbook job. |
| `job_status` | string | Final Controller job status (`successful` on completed results). |
| `artifacts` | object | Artifacts returned by Controller, or `{}`. |
| `created`, `started`, `finished` | string | Controller timestamps, or empty strings when absent. |

Controller states other than `successful` fail the step. The step cancels the
Controller job when its SDK invocation is cancelled. HTTP and authentication
errors are reported without logging credential values or Controller response
bodies.

The container entry point uses the SDK runtime server. At startup, the SDK
loads the resolved binding supplied by the Execution Plane, validates it
against the image's registration manifest, and advertises the selected compiled
revision through Health. The SDK server enforces mTLS using the per-attempt
certificate, private key, and client CA provided by the Execution Plane. See
[`docs/runtime.md`](../docs/runtime.md#connections-and-tls) for the runtime
connection contract.

HTTP 401 and 403 responses map to authentication and authorization failures.
Ambiguous 5xx responses to the launch request report `UNKNOWN` and are not
retried, since AAP may already have created the job. Explicit launch throttling
(HTTP 429) remains retryable; transient status-poll failures are retried while
the polling timeout remains.

After AAP accepts the launch, the step emits one best-effort partial result
with `job_id` and `job_url`, marked as the last partial update, before it starts
polling. This is non-terminal; the step still completes only after the
Controller job reaches a terminal state.

## Trusted runtime context

The host must supply the selected integration as `aapEndpoint` (an HTTPS base
URL). It may also supply `aapVerifySsl` and `aapCaCertificate` from the
integration's TLS configuration. The step accepts the older `aapVerifySSL` and
`aapCACertificate` names for compatibility. It does not accept a Controller URL
or authentication material in workflow inputs.

## Build

From the repository root:

```bash
make node-image NODE=aap-job TAG=local-test
```
