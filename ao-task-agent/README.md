# AO Task Agent

This private SDK Action runs the agent's message and tool decision loop in one
isolated workload. It has no model or MCP client. The SDK Toolbox asks the host
for each model turn and selected MCP tool call.

AO prepares the ordered messages and selected tool definitions before dispatch.
AO owns provider credentials, integration credentials, network access, audit,
usage, and the persisted invocation result. The workload receives extracted
file context as message text and does not fetch uploaded files.

The workload returns the final content, the model calls' provider usage, and a
tool trace that truncates each tool result at the previous AO limit. It does not
persist intermediate state or retry an uncertain host operation. Each run
accepts configurable budgets for model calls, total tool calls, and graph steps.
Their defaults preserve the previous behavior: 8 model calls, 32 tool calls, and
25 graph steps. The graph-step budget counts the initial routing step, model
turns, and tool execution rounds. Cancellation and the workload timeout also
end execution. AO treats a failed invocation as terminal for this first
iteration.

The host grants `agent.model.turn` and `agent.mcp.call` to this action. The
container entry point uses the SDK runtime server. At startup, the SDK reads
the resolved binding mounted by EP, validates it against the image's
registration manifest, and advertises the selected compiled revision through
Health. The same SDK server enforces mTLS using the per-attempt certificate,
private key, and client CA provided by EP.
