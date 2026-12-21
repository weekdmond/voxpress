from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from voxpress.config import AUDIO_31, settings


_reporter: ContextVar[Callable[[dict], Awaitable[None]] | None] = ContextVar(
    "model_usage_reporter", default=None
)


@contextmanager
def report_model_usage(callback: Callable[[dict], Awaitable[None]]):
    token = _reporter.set(callback)
    try:
        yield
    finally:
        _reporter.reset(token)


async def report_usage(usage: dict) -> None:
    if reporter := _reporter.get():
        await reporter(usage)


CHAT_PRICING_PER_1K: dict[str, tuple[Decimal, Decimal]] = {
    model: (Decimal(str(price[0])), Decimal(str(price[1])))
    for model, price in settings.dashscope_chat_pricing_map.items()
}

ASR_PRICING_PER_SEC: dict[str, Decimal] = {
    model: Decimal(str(price)) for model, price in settings.dashscope_asr_pricing_map.items()
}


def _round_cost(value: Decimal, precision: str = "0.0001") -> float:
    return float(value.quantize(Decimal(precision), rounding=ROUND_HALF_UP))


def usage_bundle(
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    total_tokens: int | None = None,
    cost_cny: float = 0.0,
    cost_pending: bool = False,
) -> dict[str, int | float]:
    total = total_tokens if total_tokens is not None else input_tokens + output_tokens
    return {
        "input_tokens": max(0, int(input_tokens)),
        "output_tokens": max(0, int(output_tokens)),
        "total_tokens": max(0, int(total)),
        "cost_pending": cost_pending,
        "cost_cny": max(0.0, float(cost_cny)),
    }


def merge_usage(*items: dict[str, Any] | None) -> dict[str, int | float]:
    total_input = 0
    total_output = 0
    total_tokens = 0
    cost = 0.0
    for item in items:
        if not item:
            continue
        total_input += int(item.get("input_tokens") or 0)
        total_output += int(item.get("output_tokens") or 0)
        total_tokens += int(item.get("total_tokens") or 0)
        cost += float(item.get("cost_cny") or 0.0)
    return usage_bundle(
        cost_pending=any(item and item.get("cost_pending") for item in items),
        input_tokens=total_input,
        output_tokens=total_output,
        total_tokens=total_tokens,
        cost_cny=_round_cost(Decimal(str(cost)), "0.000000001"),
    )


def llm_usage_from_dashscope(model: str, usage: dict[str, Any] | None) -> dict[str, int | float]:
    usage = dict(usage or {})
    input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or input_tokens + output_tokens)
    price = CHAT_PRICING_PER_1K.get(model)
    if price is None or not (
        (usage.get("prompt_tokens") is not None or usage.get("input_tokens") is not None)
        and (usage.get("completion_tokens") is not None or usage.get("output_tokens") is not None)
    ):
        return usage_bundle(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cost_pending=True,
        )
    input_rate, output_rate = price
    cost = (Decimal(input_tokens) / Decimal(1000)) * input_rate + (
        Decimal(output_tokens) / Decimal(1000)
    ) * output_rate
    return usage_bundle(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cost_cny=_round_cost(cost),
    )


# Yuan per million tokens. Keep a custom endpoint unpriced until its rates are known.
_ASR_TOKEN_RATES = {
    "cn-beijing": (Decimal("0.8"), Decimal("2.7")),
    "ap-southeast-1": (Decimal("1.094"), Decimal("3.427")),
}


def asr_usage(
    model: str, *, duration_sec: int, usage: dict | None = None, region: str | None = None
) -> dict[str, int | float]:
    raw = usage if isinstance(usage, dict) else {}

    def count(name: str) -> int | None:
        value = raw.get(name)
        return value if type(value) is int and 0 <= value <= 2_147_483_647 else None

    if model == AUDIO_31:
        inp, out = count("input_tokens"), count("output_tokens")
        rates = _ASR_TOKEN_RATES.get(region or "")
        total = count("total_tokens")
        valid = inp is not None and out is not None and (inp + out) > 0
        if total is not None and total != (inp or 0) + (out or 0):
            valid = False
        cost = Decimal(0)
        if valid and rates:
            cost = (rates[0] * inp + rates[1] * out) / 1_000_000
        return usage_bundle(
            input_tokens=inp or 0,
            output_tokens=out or 0,
            total_tokens=total,
            cost_pending=not valid or not rates,
            cost_cny=_round_cost(cost, "0.000000001"),
        )
    duration_sec = count("seconds") or count("duration") or duration_sec
    rate = ASR_PRICING_PER_SEC.get(model)
    if rate is None or duration_sec <= 0:
        return usage_bundle(cost_pending=True)
    cost = Decimal(max(0, duration_sec)) * rate
    return usage_bundle(cost_cny=_round_cost(cost))
