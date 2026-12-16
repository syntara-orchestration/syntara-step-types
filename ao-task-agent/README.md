# AO Task Agent

This private SDK Action runs the agent's message and tool decision loop in one
isolated workload. It has no model or MCP client. The SDK Toolbox asks the host
for each model turn and selected MCP tool call.

AO prepares the ordered messages and selected tool definitions before dispatch.
AO owns provider credentials, integration credentials, network access, audit,
usage, and the persisted invocation result. The workload receives extracted
file context as message text and does not fetch uploaded files.

The workload returns the final content, the model calls' provider usage, and a
bounded tool trace. It sends full tool arguments to MCP and full MCP results to
the next model call. Only the persisted trace is shortened: tool inputs are
replaced with a structured preview when their compact JSON form exceeds 2,048
characters, tool results are limited to 10,000 characters including the
truncation marker, and reasoning entries are limited to 5,000 characters.

`max_model_calls` and `max_tool_calls` default to `0`; `0` means no count limit.
Syntara administrators can set global limits, and each task-agent step can
override them. With both values at `0`, cancellation and the workload timeout
are the only runtime bounds. There is no separate graph-step budget.

The model-call count includes final-answer, structured-extraction, and fallback
calls. A tool-using run needs a later model call to produce its answer. If the
model-call limit is reached first, or if a returned batch of tool calls exceeds
the remaining tool-call budget, the invocation fails. The workload does not
execute part of an oversized batch or return a partial answer. AO treats a
failed invocation as terminal. The workload does not persist intermediate
state or retry an uncertain host operation.

The host grants `agent.model.turn` and `agent.mcp.call` to this action. The
container entry point uses the SDK runtime server. At startup, the SDK reads
the resolved binding mounted by EP, validates it against the image's
registration manifest, and advertises the selected compiled revision through
Health. The same SDK server enforces mTLS using the per-attempt certificate,
private key, and client CA provided by EP.
