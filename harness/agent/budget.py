"""Dùng số dư do runtime cấp cho cả lượt.

Khi chạy local, truyền --benchmark-per-run-fuse-usd 0.01 cho simulation.watch_agent.
"""
from __future__ import annotations

from typing import Any, Mapping

from harness.runtime.models_catalog import cheapest_chat_model, compute_standardized_cost

DEFAULT_BALANCE_USD = 0.01  # Dự phòng khi công cụ không cung cấp số dư.
LOW_BALANCE_USD = DEFAULT_BALANCE_USD * 0.25
DECISION_USD = compute_standardized_cost("gemini-decision-1", {"calls": 1})


def remaining_usd(ctx: Mapping[str, Any]) -> float:
    """Runtime đã tính phí của mọi phòng, cả Vision và đối soát."""
    try:
        return max(0.0, float(ctx["budget_remaining_usd"]))
    except (KeyError, ValueError, TypeError):
        return DEFAULT_BALANCE_USD


def plan_call(model: str, system: str, prompt: str, max_tokens: int, left: float) -> tuple[str, int, float] | None:
    """Ước lượng dư đầu vào bằng số byte UTF-8, cộng khung chat và phần dự phòng công cụ."""
    usage = {"input_tokens": len(system.encode()) + len(prompt.encode()) + 512,
             "output_tokens": max_tokens}
    reserve = 2 * DECISION_USD
    cheapest = cheapest_chat_model()
    for candidate in dict.fromkeys((model or cheapest, cheapest)):
        bound = compute_standardized_cost(candidate, usage)
        if bound + reserve <= left:
            return candidate, max_tokens, bound
    # Khi còn ít tiền, dành đủ chỗ cho một hành động JSON ngắn thay vì
    # từ chối vì không đủ tiền cho toàn bộ hạn mức đầu ra.
    usage["output_tokens"] = min(max_tokens, 384)
    bound = compute_standardized_cost(cheapest, usage)
    if bound + reserve <= left:
        return cheapest, usage["output_tokens"], bound
    return None
