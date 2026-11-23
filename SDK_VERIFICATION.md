# Runtime dependency layout

The step workload images install `syntara-plugin-contracts`, which provides the
runtime APIs used by the step implementations and their `ContainerService` entrypoints.
The shared `script-runtime`, `http-request`, and `aap-job-template` package
metadata declare contracts as direct runtime dependencies. The Python and Bash
workload images package that shared runtime with their own manifests and pin
contracts through `CONTRACTS_VERSION`. The aap-wf image installs its runtime
closure from `aap-wf/requirements.txt`, a hashed export of `uv.lock`, using
`pip install --require-hashes`.

The repository also uses `syntara-plugin-sdk` in its development dependency group.
Tests use its plugin settings and compilation APIs (`load_settings`, `BuildRequest`,
and `compile_workspace`) to validate the step descriptors and their runtime bindings.
Those authoring APIs are not imported by the step workload source.

`uv.lock` records both packages for development. Container builds install only the
contracts package and the step package, keeping the plugin authoring tools out of the
workload images.
