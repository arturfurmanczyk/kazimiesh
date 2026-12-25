import json
from decimal import Decimal

import anthropic
import httpx2
import pytest

from kazimiesh.core.settings import Settings
from kazimiesh.diagnosis.model import (
    PRICES, ClaudeModel, Model, ModelError, Request, UnknownModel, Usage, cost, highest_cost,
)

TOOL = {"name": "read", "description": "d", "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}
REQUEST = Request(system="rules", tools=(TOOL,), messages=[{"role": "user", "content": "go"}], max_tokens=100)


def answer(**changes):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "abc"},
            {"type": "tool_use", "id": "t1", "name": "read", "input": {"path": "a.py"}},
        ],
        "stop_reason": "tool_use", "stop_sequence": None,
        "usage": {"input_tokens": 10, "cache_creation_input_tokens": 20,
                  "cache_read_input_tokens": 30, "output_tokens": 40},
    } | changes


def claude(handler, name="claude-sonnet-5-6"):
    """The real client of the anthropic package over a transport that never uses the network."""
    client = anthropic.Anthropic(
        api_key="test", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    waits = []
    return ClaudeModel(name, client, sleep=waits.append), waits


def test_the_default_model_has_a_price():
    assert Settings(apps=()).model in PRICES


def test_an_unknown_model_is_refused_at_once():
    with pytest.raises(UnknownModel):
        ClaudeModel("claude-invented-9", client=None)
    with pytest.raises(UnknownModel):
        cost("claude-invented-9", Usage(1, 1))


def test_cost_in_millionths_of_a_dollar():
    usage = Usage(1_000_000, 1_000_000, cache_write_tokens=1_000_000, cache_read_tokens=1_000_000)
    assert cost("claude-sonnet-5-6", usage) == 14_600_000  # 2 + 10 + 2.50 + 0.10 dollars
    assert cost("claude-sonnet-5-6", Usage(0, 0, cache_read_tokens=1)) == 1  # rounded up


def test_long_prompts_cost_more_where_the_price_list_says_so():
    assert cost("claude-haiku-5-5", Usage(100_000, 1000)) == 10_500
    assert cost("claude-haiku-5-5", Usage(1, 1000, cache_read_tokens=100_000)) == 7_501
    assert highest_cost("claude-haiku-5-5", 100_001, 0) == 62_501


@pytest.mark.parametrize("name", PRICES)
def test_the_highest_cost_covers_every_split_of_the_input(name):
    for split in ((900, 0, 0), (0, 900, 0), (0, 0, 900), (300, 300, 300)):
        usage = Usage(split[0], 50, cache_write_tokens=split[1], cache_read_tokens=split[2])
        assert cost(name, usage) <= highest_cost(name, 900, 50)
    assert all(isinstance(value, Decimal) for value in (PRICES[name].input, PRICES[name].output))


def test_sends_the_documented_request_and_reads_the_reply():
    seen = []

    def handler(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx2.Response(200, json=answer())

    model, _ = claude(handler)
    assert isinstance(model, Model)
    reply = model.turn(REQUEST)
    path, body = seen[0]
    assert path == "/v1/messages"
    assert body == {
        "model": "claude-sonnet-5-6", "max_tokens": 100, "system": "rules", "tools": [TOOL],
        "messages": [{"role": "user", "content": "go"}],
        "cache_control": {"type": "ephemeral"},
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"},
    }
    assert reply.stop == "tool_use"
    assert [(c.id, c.name, c.input) for c in reply.calls] == [("t1", "read", {"path": "a.py"})]
    assert reply.usage == Usage(10, 40, cache_write_tokens=20, cache_read_tokens=30)
    assert reply.usage.prompt_tokens == 60

    # The content goes back unchanged, with its thinking block.
    model.turn(Request("rules", (TOOL,), [{"role": "assistant", "content": reply.content}], 100))
    assert seen[1][1]["messages"][0]["content"] == answer()["content"]


@pytest.mark.parametrize("stop", ["max_tokens", "refusal", "schema_enforcement_failed", "end_turn"])
def test_calls_count_only_when_the_model_stopped_to_use_tools(stop):
    model, _ = claude(lambda request: httpx2.Response(200, json=answer(stop_reason=stop)))
    reply = model.turn(REQUEST)
    assert reply.stop == stop and reply.calls == ()


def test_waits_and_tries_again_when_the_service_is_busy():
    statuses = [529, 429, 200]

    def handler(request):
        status = statuses.pop(0)
        return httpx2.Response(status, json=answer() if status == 200 else {})

    model, waits = claude(handler)
    assert model.turn(REQUEST).stop == "tool_use"
    assert len(waits) == 2


@pytest.mark.parametrize("status,tries,down", [
    (400, 1, False), (413, 1, False), (401, 1, True), (404, 1, True), (504, 1, True), (500, 3, True), (529, 3, True)])
def test_errors_carry_only_a_code(status, tries, down):
    count = []

    def handler(request):
        count.append(1)
        return httpx2.Response(status, json={"error": {"message": "private words"}})

    model, _ = claude(handler)
    with pytest.raises(ModelError) as error:
        model.turn(REQUEST)
    assert str(error.value) == f"status_{status}"
    assert error.value.__cause__ is None and error.value.__suppress_context__
    assert error.value.maybe_billed == (status == 504)
    assert error.value.service_down == down
    assert len(count) == tries


@pytest.mark.parametrize("raised,maybe_billed", [
    (httpx2.ReadTimeout("x"), True), (httpx2.ReadError("x"), True),
    (httpx2.ConnectError("x"), False), (httpx2.ConnectTimeout("x"), False),
])
def test_a_lost_answer_is_not_asked_for_twice(raised, maybe_billed):
    count = []

    def handler(request):
        count.append(1)
        raise raised

    model, _ = claude(handler)
    with pytest.raises(ModelError) as error:
        model.turn(REQUEST)
    assert (str(error.value), error.value.maybe_billed, len(count)) == ("connection", maybe_billed, 1)
    assert error.value.service_down
