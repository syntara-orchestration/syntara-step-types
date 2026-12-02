# Python Script

Runs Python source in an isolated subprocess and captures its output. The final
non-empty stdout line is parsed as JSON when it contains valid JSON.

## Inputs

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `code` | string | Yes | — | Python source code |
| `environment` | object | No | `{}` | Extra environment variables |
| `max_output_bytes` | integer | No | `276480` | Bytes captured per stream before truncation (1–2097152); combined serialized output is limited to 2000000 bytes |

## Outputs

| Field | Type | Description |
| --- | --- | --- |
| `return_code` | integer | Process exit code (`0` = success) |
| `stdout` | string | Standard output |
| `stderr` | string | Standard error |
| `stdout_json` | any | Parsed JSON from stdout, when valid |

When the combined serialized result reaches its 2000000-byte limit, output is
trimmed across stdout and stderr and `stdout_json` is set to `null` because the
captured stdout may no longer be valid JSON.

## Build

From the repository root:

```bash
make node-image NODE=script-python TAG=local-test
```

The SDK build creates the workload OCI archive; Make loads it into the selected
local container engine as `localhost/syntara-node-script-python:local-test`.
