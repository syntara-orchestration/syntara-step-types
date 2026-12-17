# Credential-bound extra_vars delivery contract (AAP-106325)

The `aap-job` and `aap-wf` container steps accept `extra_var_credentials`: a
map of extra_vars variable name (for example a survey password field) to a
Secret Value credential, identified by its canonical credential UUID. The
in-process activities already resolve such bindings (AAP-104204, syntara PR
#1743); this document defines how the same bindings reach the step containers
through the Execution Plane credential mechanism — never through the plain
step input, so resolved secrets never appear in stored inputs, API responses,
or audit events.

## Input rules (mirrors AO)

- Variable names must be non-empty with no surrounding whitespace
  (`^\S(.*\S)?$`).
- Binding values must be literal canonical credential UUIDs
  (`^[0-9a-f]{8}-...-[0-9a-f]{12}$`); template expressions are rejected.
- A variable must not carry both a literal `extra_vars` value and a binding.
- `aap-wf` additionally rejects a binding for the reserved correlation-token
  key `_syntara_launch_token`.

## Delivery design: indexed Secret Value recipes

`credential_bindings` maps one recipe ID to one credential, and recipe IDs
must be unique per node, while bound variable names differ per job template.
To deliver several Secret Value credentials to one container, each step
declares an indexed family of Secret Value credential recipes:

```
syntara.aap.extra-var-0 … syntara.aap.extra-var-14
```

(15 slots; with `syntara.aap.auth` they fill the 16-entry `credentialTypes`
contract cap, which also matches the Execution Plane's 16-binding per-node
limit.)

Each recipe resolves a Secret Value credential to a document
`{"value": "<secret>"}` (`secretFields: [value]`, static issuance).

## Orchestrator obligations (AO side)

For a node with `extra_var_credentials`, the orchestrator must:

1. Sort the bound variable names (deterministic order) and emit
   `credential_bindings` entries `syntara.aap.extra-var-<i>` for the i-th
   variable, alongside the existing `syntara.aap.auth` binding.
2. Project the slot ordering into the step's non-secret runtime_context under
   the key `aapExtraVarNames` as a JSON array of variable names, e.g.
   `["api_key", "survey_pw"]` (slot order).
3. Reject more than 15 bound variables per node at save time.

The container fails closed with `POLICY_DENIED` (no launch) when the projected
`aapExtraVarNames` is missing, malformed, or does not cover exactly the bound
variables — a partial or padded delivery would bind a secret to the wrong
variable.

## Container obligations (this repo)

1. Validate the input map per the rules above (input model + manifest schema).
2. Resolve each slot via `context.credential("syntara.aap.extra-var-<i>")`.
3. Merge `{variable: secret}` into the launch `extra_vars` only at
   launch-body build time (`secret_extra_vars` overlay), after which the AAP
   correlation token (`aap-wf`) still wins over both.

Resolved values live only in the launch request; they are never placed on the
pydantic input model (whose validation errors echo input content), never in
step results or partial results, and the SDK credential fingerprint scanner
blocks them from logs.

## References

- AAP-106325 — carry credential-bound extra_vars into the AAP step containers
- AAP-104204 — survey password answers bound to Secret Value credentials (AO)
- `aap-job/src/syntara_node_aap_job/_extra_vars.py` — container-side resolver
- `aap-wf/src/syntara_node_aap_wf/_extra_vars.py` — container-side resolver
