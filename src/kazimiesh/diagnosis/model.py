"""One turn with a model that may ask for tools, and what it costs."""

import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

import anthropic
import httpx2


class UnknownModel(ValueError):
    """The model has no price here, so its cost could not be limited."""


class ModelError(RuntimeError):
    """The call failed; str() is a reason code.

    `maybe_billed` is true when the request may have been worked on although no answer came.
    `service_down` is true when the next request, about anything else, would fail as well.
    `kind` says what was wrong, for the log: a name from code, never words of an answer."""

    def __init__(self, code: str, *, maybe_billed: bool = False, service_down: bool = False, kind: str = ""):
        super().__init__(code)
        self.kind = kind
        self.maybe_billed = maybe_billed
        self.service_down = service_down


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens, which is also millionths of a dollar per token."""

    input: Decimal
    cache_write: Decimal  # the 5-minute cache, the only one used here
    cache_read: Decimal
    output: Decimal


def _price(*values: str) -> Price:
    return Price(*map(Decimal, values))


# Checked on 2026-12-24: https://platform.claude.com/docs/en/about-claude/pricing
# Only models that accept the request built by ClaudeModel: adaptive thinking, effort, strict tools.
PRICES: Mapping[str, Price] = {
    "claude-fable-5-2": _price("8", "10", "0.20", "40"),
    "claude-opus-5-6": _price("4", "5", "0.20", "20"),
    "claude-opus-5-5": _price("4", "5", "0.20", "20"),
    "claude-sonnet-5-6": _price("2", "2.50", "0.10", "10"),
    "claude-sonnet-5-5": _price("2", "2.50", "0.10", "10"),
    "claude-haiku-5-5": _price("0.10", "0.125", "0.01", "0.50"),
}
# A request with a longer prompt pays these prices for all of its tokens.
_LONG_PROMPT = 100_000
_LONG_PRICES: Mapping[str, Price] = {
    "claude-haiku-5-5": _price("0.50", "0.625", "0.05", "2.50"),
}


@dataclass(frozen=True)
class Usage:
    input_tokens: int  # neither written to the cache nor read from it
    output_tokens: int
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    billed_microusd: int | None = None  # what the service says it charged

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_write_tokens + self.cache_read_tokens


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: Any  # written by the model: check it before use


@dataclass(frozen=True)
class Request:
    system: str
    tools: Sequence[Mapping[str, Any]]
    messages: Sequence[Mapping[str, Any]]
    max_tokens: int


@dataclass(frozen=True)
class Reply:
    content: Any  # goes back unchanged as the content of the assistant message
    calls: tuple[ToolCall, ...]  # empty unless the model stopped to use tools
    stop: str
    usage: Usage


@runtime_checkable
class Model(Protocol):
    name: str  # a key of PRICES, or the model has a `price` of its own

    def turn(self, request: Request) -> Reply:
        """Send the whole conversation and give the next reply, or raise ModelError."""
        ...


def cost(model: str, usage: Usage, price: Price | None = None) -> int:
    """Return the cost in millionths of a dollar, rounded up. `price` is for a model outside PRICES."""
    if usage.billed_microusd is not None:
        return usage.billed_microusd
    price = price or _price_of(model, usage.prompt_tokens)
    return math.ceil(
        usage.input_tokens * price.input
        + usage.cache_write_tokens * price.cache_write
        + usage.cache_read_tokens * price.cache_read
        + usage.output_tokens * price.output
    )


def highest_cost(model: str, prompt_tokens: int, max_tokens: int, price: Price | None = None) -> int:
    """Return the cost when nothing comes from the cache and the whole answer is used."""
    return cost(model, Usage(0, max_tokens, cache_write_tokens=prompt_tokens), price)


def _price_of(model: str, prompt_tokens: int) -> Price:
    if model not in PRICES:
        raise UnknownModel("this model has no known price")
    if prompt_tokens > _LONG_PROMPT and model in _LONG_PRICES:
        return _LONG_PRICES[model]
    return PRICES[model]


class ClaudeModel:
    # Answers with these codes are not billed and may pass.
    _BUSY = (429, 500, 502, 503, 529)
    _WAITS_S = (5, 30)
    # These are about the content of one request. All others, also a refused key, concern every request.
    _ONE_REQUEST = (400, 413, 422)
    price: Price | None = None  # it stands in PRICES
    _extra: Mapping[str, Any] | None = None  # what the service takes beside the documented request

    def __init__(self, name: str, client: anthropic.Anthropic, *, sleep: Callable[[float], None] = time.sleep):
        if self.price is None:
            _price_of(name, 0)
        self.name = name
        # The client's own retries are off: it would also repeat a request whose answer was lost,
        # which may be billed again without anyone counting it.
        self._client = client.with_options(max_retries=0, timeout=600)
        self._sleep = sleep

    def turn(self, request: Request) -> Reply:
        waits = list(self._WAITS_S)
        while True:
            try:
                message = self._client.messages.create(
                    model=self.name,
                    max_tokens=request.max_tokens,
                    system=request.system,
                    tools=list(request.tools),
                    messages=list(request.messages),
                    cache_control={"type": "ephemeral"},
                    thinking={"type": "adaptive"},
                    output_config={"effort": "medium"},
                    extra_body=self._extra,
                )
            except anthropic.APIConnectionError as error:
                never_sent = isinstance(error.__cause__, (httpx2.ConnectError, httpx2.ConnectTimeout))
                raise ModelError(
                    "connection", maybe_billed=not never_sent, service_down=True
                ) from None
            except anthropic.APIStatusError as error:
                if error.status_code not in self._BUSY or not waits:
                    raise ModelError(
                        f"status_{error.status_code}",
                        maybe_billed=error.status_code == 504,
                        service_down=error.status_code not in self._ONE_REQUEST,
                    ) from None
                self._sleep(waits.pop(0))
            except (anthropic.AnthropicError, ValueError) as error:
                raise ModelError("bad_answer", maybe_billed=True, kind=type(error).__name__) from None
            else:
                return self._read(message)

    def _read(self, message: anthropic.types.Message) -> Reply:
        return _reply(message)


class OpenRouterModel(ClaudeModel):
    """Any model of OpenRouter, which takes the same requests as Anthropic.

    Many companies serve one model there, each at its own price. So the owner names the highest
    price, and the request goes only to those that ask no more and keep no data."""

    def __init__(
        self, name: str, client: anthropic.Anthropic, input_usd: Decimal, output_usd: Decimal, *,
        sleep: Callable[[float], None] = time.sleep,
    ):
        # Writing to the cache may cost a quarter more than reading; a cheaper read is not relied on.
        self.price = Price(input_usd, input_usd * Decimal("1.25"), input_usd, output_usd)
        self._extra = {"provider": {
            "max_price": {"prompt": f"{input_usd:f}", "completion": f"{output_usd:f}", "request": "0"},
            "zdr": True,
            "data_collection": "deny",
        }}
        super().__init__(name, client, sleep=sleep)

    def _read(self, message: anthropic.types.Message) -> Reply:
        try:
            reply = _reply(message)
            billed = _billed(message.usage)
        except (AttributeError, TypeError, ValueError, ArithmeticError) as error:
            # An error can come with the status of a success; then the parts of an answer are missing.
            raise ModelError("bad_answer", maybe_billed=True, kind=type(error).__name__) from None
        if billed is None and not (reply.usage.prompt_tokens and reply.usage.output_tokens):
            raise ModelError("bad_answer", maybe_billed=True, kind="no_usage")  # its cost would be unknown
        return replace(reply, usage=replace(reply.usage, billed_microusd=billed))


def _billed(usage: Any) -> int | None:
    """Return the charge that OpenRouter reports, in millionths of a dollar, rounded up."""
    given = getattr(usage, "cost", None)
    # With a key of the model's maker behind OpenRouter, the maker charges as well.
    if given is None or getattr(usage, "is_byok", False):
        return None
    charge = Decimal(str(given))
    if not charge.is_finite() or charge < 0:
        return None
    return math.ceil(charge * 1_000_000)


def _reply(message: anthropic.types.Message) -> Reply:
    stop = message.stop_reason or "unknown"
    # After any other stop a call may be cut short, so it must not run.
    calls = tuple(
        ToolCall(block.id, block.name, block.input)
        for block in message.content
        if block.type == "tool_use" and stop == "tool_use"
    )
    usage = message.usage
    return Reply(
        content=message.content,
        calls=calls,
        stop=stop,
        usage=Usage(
            usage.input_tokens,
            usage.output_tokens,
            cache_write_tokens=usage.cache_creation_input_tokens or 0,
            cache_read_tokens=usage.cache_read_input_tokens or 0,
        ),
    )
