"""Ngân sách dùng chung cho mọi phòng trong một lượt, tính theo bảng giá của lab."""
from __future__ import annotations

from typing import Any, Mapping

from harness.runtime.models_catalog import cheapest_chat_model, compute_standardized_cost

RUN_LIMIT_USD = 0.01
LOW_BALANCE_USD = RUN_LIMIT_USD * 0.25


def remaining_usd(ctx: Mapping[str, Any]) -> float:
    """Tính phần đã chi từ số dư của runtime, kể cả Vision và đối soát."""
    memory = ctx.get("memory")
    try:
        balance = max(0.0, float(ctx["budget_remaining_usd"]))
    except (KeyError, ValueError, TypeError):
        return RUN_LIMIT_USD
    start = memory.setdefault("_initial_budget_usd", balance) if isinstance(memory, dict) else balance
    spent = max(0.0, start - balance)
    return round(max(0.0, min(balance, RUN_LIMIT_USD - spent)), 6)


def plan_call(model: str, system: str, prompt: str, max_tokens: int, left: float) -> tuple[str, float] | None:
    """Ước lượng dư đầu vào bằng số byte UTF-8, cộng khung chat và phần dự phòng công cụ."""
    usage = {"input_tokens": len(system.encode()) + len(prompt.encode()) + 512,
             "output_tokens": max_tokens}
    reserve = compute_standardized_cost("gemini-decision-1", {"calls": 2})
    cheapest = cheapest_chat_model()
    for candidate in dict.fromkeys((model or cheapest, cheapest)):
        bound = compute_standardized_cost(candidate, usage)
        if bound + reserve <= left:
            return candidate, bound
    return None
