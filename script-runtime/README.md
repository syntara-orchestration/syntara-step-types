# Shared script runtime

The Python and Bash plugins are separate cards with independent workload images.
Their step classes share this package's subprocess execution, cancellation, and
output-capture implementation.

Nonzero subprocess exits remain deliberate SDK failures. Their structured
`error_result_json` includes `return_code`, `stdout`, and `stderr` so callers can
show the captured output alongside the failure. Rebuild both workload images
to pick up this behavior.

This uses the existing structured-error support in the repository-pinned SDK;
no SDK release is required. Consumers must carry the extra error fields through
their own error mapping before users can see them.

Failed scripts return `BUSINESS_RULE_FAILED` with `return_code`, `stdout`, and
`stderr`. Logs are truncated at valid UTF-8 boundaries when the complete canonical
error JSON exceeds 1,048,576 bytes, including metadata and the truncation notice.
Consumers must preserve these fields in downstream error mapping.
