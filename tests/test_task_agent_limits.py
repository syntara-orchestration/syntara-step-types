"""Unit tests for task-agent budgets, loop behavior, and trace limits."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from syntara_node_ao_task_agent._models import AOTaskAgentInput
from syntara_node_ao_task_agent.executor import (
    AOTaskAgentStep,
    _execute_tool_calls,
)


def _tool_call(call_id: str, arguments: dict[str, object] | None = None) -> dict[str, object]:
    return {
        "tool_call_id": call_id,
        "handle": f"handle-{call_id}",
        "name": "lookup",
        "arguments": arguments or {},
    }


def _inputs(**overrides: object) -> AOTaskAgentInput:
    return AOTaskAgentInput(
        contract_version=1,
        messages=[{"role": "user", "content": "hello"}],
        **overrides,
    )


@pytest.mark.parametrize("field", ["max_model_calls", "max_tool_calls"])
def test_unset_budgets_default_to_unlimited(field: str) -> None:
    assert getattr(_inputs(), field) == 0


@pytest.mark.parametrize("field", ["max_model_calls", "max_tool_calls"])
def test_negative_budget_is_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        _inputs(**{field: -1})


def test_model_budget_allows_a_final_answer_on_the_last_call() -> None:
    model_turn = Mock(return_value={"content": "done"})
    context = SimpleNamespace(cancelled=False, toolbox=SimpleNamespace(model_turn=model_turn))

    output = AOTaskAgentStep().run(_inputs(max_model_calls=1), context)

    assert output.content == "done"
    assert output.last_turn_index == 1
    model_turn.assert_called_once()


def test_model_budget_rejects_tools_on_the_last_call_before_running_them() -> None:
    call_mcp_tool = Mock(return_value={"content": "result"})
    model_turn = Mock(return_value={"tool_calls": [_tool_call("call-1")]})
    context = SimpleNamespace(
        cancelled=False,
        toolbox=SimpleNamespace(model_turn=model_turn, call_mcp_tool=call_mcp_tool),
    )

    with pytest.raises(RuntimeError, match="before tool results could be processed"):
        AOTaskAgentStep().run(_inputs(max_model_calls=1), context)

    call_mcp_tool.assert_not_called()


def test_tool_budget_allows_exactly_the_configured_number_of_calls() -> None:
    call_mcp_tool = Mock(return_value={"content": "result"})
    context = SimpleNamespace(toolbox=SimpleNamespace(call_mcp_tool=call_mcp_tool))
    tools_used: list[str] = []

    has_tool_calls = _execute_tool_calls(
        context,
        {"tool_calls": [_tool_call("call-1")]},
        turn_index=1,
        max_model_calls=0,
        max_tool_calls=1,
        model_started_at=0,
        messages=[],
        tools_used=tools_used,
        tool_trace=[],
    )

    assert has_tool_calls
    assert tools_used == ["lookup"]
    call_mcp_tool.assert_called_once()


def test_tool_budget_rejects_an_overflowing_batch_without_partial_execution() -> None:
    call_mcp_tool = Mock(return_value={"content": "result"})
    context = SimpleNamespace(toolbox=SimpleNamespace(call_mcp_tool=call_mcp_tool))
    response = {"tool_calls": [_tool_call("call-1"), _tool_call("call-2")]}

    with pytest.raises(RuntimeError, match="tool call limit"):
        _execute_tool_calls(
            context,
            response,
            turn_index=1,
            max_model_calls=0,
            max_tool_calls=1,
            model_started_at=0,
            messages=[],
            tools_used=[],
            tool_trace=[],
        )

    call_mcp_tool.assert_not_called()


def test_tool_budget_counts_calls_across_model_turns() -> None:
    call_mcp_tool = Mock(return_value={"content": "result"})
    model_turn = Mock(
        side_effect=[
            {"tool_calls": [_tool_call("call-1")]},
            {"tool_calls": [_tool_call("call-2")]},
        ]
    )
    context = SimpleNamespace(
        cancelled=False,
        toolbox=SimpleNamespace(model_turn=model_turn, call_mcp_tool=call_mcp_tool),
    )

    with pytest.raises(RuntimeError, match="tool call limit"):
        AOTaskAgentStep().run(_inputs(max_tool_calls=1), context)

    assert call_mcp_tool.call_count == 1


def test_structured_extraction_fails_when_no_model_call_budget_remains() -> None:
    model_turn = Mock(return_value={"content": "answer"})
    context = SimpleNamespace(cancelled=False, toolbox=SimpleNamespace(model_turn=model_turn))

    with pytest.raises(RuntimeError, match="before structured output could be extracted"):
        AOTaskAgentStep().run(
            _inputs(
                response_schema={"type": "object"}, tools=[{"name": "lookup"}], max_model_calls=1
            ),
            context,
        )

    model_turn.assert_called_once()


def test_structured_extraction_uses_the_remaining_model_call() -> None:
    model_turn = Mock(
        side_effect=[
            {"content": "answer"},
            {"parsed_output": {"answer": "done"}},
        ]
    )
    context = SimpleNamespace(cancelled=False, toolbox=SimpleNamespace(model_turn=model_turn))

    output = AOTaskAgentStep().run(
        _inputs(response_schema={"type": "object"}, tools=[{"name": "lookup"}], max_model_calls=2),
        context,
    )

    assert output.content == {"answer": "done"}
    assert output.last_turn_index == 2
    assert model_turn.call_count == 2


def test_unlimited_budget_stops_when_the_model_returns_a_final_answer() -> None:
    call_mcp_tool = Mock(side_effect=[{"content": "first result"}, {"content": "second result"}])
    model_turn = Mock(
        side_effect=[
            {"tool_calls": [_tool_call("call-1")]},
            {"tool_calls": [_tool_call("call-2")]},
            {"content": "done"},
        ]
    )
    context = SimpleNamespace(
        cancelled=False,
        toolbox=SimpleNamespace(model_turn=model_turn, call_mcp_tool=call_mcp_tool),
    )

    output = AOTaskAgentStep().run(_inputs(), context)

    assert output.content == "done"
    assert output.last_turn_index == 3
    assert model_turn.call_count == 3
    assert call_mcp_tool.call_count == 2


def test_trace_limits_do_not_truncate_arguments_or_results_sent_to_the_agent() -> None:
    arguments = {"payload": "x" * 3_000}
    tool_result = "y" * 12_000
    call_mcp_tool = Mock(return_value={"content": tool_result})
    model_turn = Mock(
        side_effect=[
            {"tool_calls": [_tool_call("call-1", arguments)]},
            {"content": "done"},
        ]
    )
    context = SimpleNamespace(
        cancelled=False,
        toolbox=SimpleNamespace(model_turn=model_turn, call_mcp_tool=call_mcp_tool),
    )

    output = AOTaskAgentStep().run(
        _inputs(tools=[{"name": "lookup"}], max_model_calls=2, max_tool_calls=1), context
    )

    sent_arguments = call_mcp_tool.call_args.args[0]["arguments"]
    assert sent_arguments == arguments
    next_turn_messages = model_turn.call_args_list[1].args[0]["messages"]
    assert next_turn_messages[-1]["content"] == tool_result
    trace_input = output.tool_trace[0]["tool_input"]
    assert isinstance(trace_input, dict)
    assert trace_input["truncated"] is True
    assert len(trace_input["preview"]) == 2_048
    assert len(output.tool_trace[1]["tool_output"]) == 10_000
    assert output.tool_trace[1]["tool_output"].endswith("... [truncated]")
    assert output.tool_trace[1]["truncated"] is True


def test_reasoning_trace_is_bounded_and_marks_truncation() -> None:
    context = SimpleNamespace(
        toolbox=SimpleNamespace(call_mcp_tool=Mock(return_value={"content": "ok"}))
    )
    tool_trace: list[dict[str, Any]] = []

    _execute_tool_calls(
        context,
        {"content": "r" * 6_000, "tool_calls": [_tool_call("call-1")]},
        turn_index=1,
        max_model_calls=0,
        max_tool_calls=0,
        model_started_at=0,
        messages=[],
        tools_used=[],
        tool_trace=tool_trace,
    )

    assert len(tool_trace[0]["content"]) == 5_000
    assert tool_trace[0]["content"].endswith("... [truncated]")
    assert tool_trace[0]["truncated"] is True
