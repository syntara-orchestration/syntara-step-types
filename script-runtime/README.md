# Shared script runtime

The Python and Bash plugins are separate cards with independent workload images.
Their step classes share this package's subprocess execution, cancellation, and
output-capture implementation.

A change under this directory triggers Konflux rebuilds of both the `ao-python`
and `ao-bash` step images; their `.tekton` CEL expressions match `script-runtime/`.
