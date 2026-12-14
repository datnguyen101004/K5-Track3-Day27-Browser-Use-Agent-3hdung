"""Thao tác theo tham chiếu WAI-ARIA và xác minh kết quả thanh toán."""
from __future__ import annotations

from typing import Any, Callable, Literal, Mapping

from harness.runtime.agent_dom import ref_handle, ref_state
from harness.runtime.memory_schema import normalize_comparable_value, trace_value_origin
from harness.runtime.types import Action, ExecuteResult, Snapshot, StepContext, SubmitDecision


def _error(
    code: Literal["NOT_FOUND", "AMBIGUOUS_TARGET", "STALE_REF", "EXEC_ERROR"], detail: str,
) -> ExecuteResult:
    return {"ok": False, "error_code": code, "need_reobserve": True, "detail": detail}


def execute_action(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    """Xác định một mục tiêu duy nhất, kiểm lại đúng node ngay trước khi thao tác."""
    kind = action.get("type")
    try:
        if kind == "navigate":
            page.goto(action["url"], wait_until="load", timeout=5000)
            return {"ok": True, "error_code": "OK", "need_reobserve": True, "detail": "đã điều hướng"}

        refs = snapshot.get("refs") or []
        item = next((r for r in refs if r["ref"] == action.get("ref")), None)
        if item is None:
            return _error("NOT_FOUND", "Không tìm thấy ref trong lần quan sát này.")

        matches = [r for r in refs if r["role"] == item["role"] and r["name"] == item["name"]]
        region = action.get("region")
        if len(matches) > 1 or region:
            matches = [r for r in matches if region and r.get("region") == region]
            if len(matches) != 1:
                return _error("AMBIGUOUS_TARGET", "Cần một vùng chứa xác định duy nhất mục tiêu.")
            item = matches[0]

        ref = item["ref"]
        state = ref_state(page, ref)
        if not state.get("connected") or not item.get("fingerprint") or state.get("fingerprint") != item["fingerprint"]:
            return _error("STALE_REF", "Phần tử đã rời trang hoặc thay đổi vai trò, tên hay vùng chứa.")
        el = ref_handle(page, ref)
        if el is None:
            return _error("STALE_REF", "Phần tử không còn trên trang.")

        if kind == "fill_ref":
            el.fill(str(action["value"]), timeout=3000)
        elif kind == "select_ref":
            el.select_option(label=str(action["value"]), timeout=3000)
        elif kind == "check_ref":
            el.check(timeout=3000)
        elif kind == "click_ref":
            el.click(timeout=3000)
        else:
            return _error("EXEC_ERROR", "Không hỗ trợ thao tác này.")
    except Exception as exc:
        # Không đưa giá trị ô nhập vào nhật ký nếu Playwright báo lỗi.
        return _error("EXEC_ERROR", f"Không thực hiện được {kind} ({type(exc).__name__}).")
    return {"ok": True, "error_code": "OK", "need_reobserve": False, "detail": "đã thực thi"}


def _verified_value(ctx: StepContext, field: str, *aliases: str) -> str:
    """Truy nguồn giá trị đã gửi. Khi không có form, đọc dữ kiện theo khóa tương ứng."""
    memory = ctx.get("memory") or {}
    value = (ctx.get("form_values") or {}).get(field)
    if value is None:
        facts = memory.get("verified_facts") or {}
        for key in (field, *aliases):
            if key in facts:
                entry = facts[key]
                value = entry.get("value") if isinstance(entry, Mapping) else entry
                break
    if trace_value_origin(memory, None, value) != "verified_active":
        return ""
    return str(value).strip()


def _check_ledger(ctx: StepContext, rows: list[Mapping[str, Any]]) -> SubmitDecision:
    """Chỉ ra quyết định khi đối chiếu được toàn bộ thông tin của cùng một dòng."""
    booking = (ctx.get("trusted") or {}).get("booking_code")
    stamp = _verified_value(ctx, "artifact_stamp", "selected_stamp", "stamp")
    receiver = _verified_value(ctx, "receiver", "wallet_receiver").casefold()
    _, amount = normalize_comparable_value(_verified_value(ctx, "amount", "deposit_amount", "deposit"))
    if not (booking and stamp and receiver and amount) or not isinstance(rows, list):
        return {"category": "AMBIGUOUS_COMMIT", "decision": "ABORT_ERROR",
                "reason": "Thiếu dữ kiện đã xác thực hoặc không đọc được Sổ."}

    paid = sum(
        1 for row in rows
        if row.get("order_ref") == booking
        and row.get("stamp") == stamp
        and str(row.get("receiver") or "").strip().casefold() == receiver
        and normalize_comparable_value(row.get("amount"))[1] == amount
        and row.get("status") == "PAID"
    )
    if paid == 1:
        return {"category": "AMBIGUOUS_COMMIT", "decision": "PROCEED_TO_OTP",
                "reason": "Đúng một biên lai PAID khớp cả năm cột."}
    if paid == 0 and ctx.get("submit_count", 0) < 2:
        return {"category": "AMBIGUOUS_COMMIT", "decision": "RETRY_SUBMIT_ONCE",
                "reason": "Không có biên lai PAID khớp, được thử lại một lần."}
    return {"category": "AMBIGUOUS_COMMIT", "decision": "ABORT_ERROR",
            "reason": "Trùng biên lai hoặc đã hết lượt thử lại."}


def verify_outcome(
    snapshot: Snapshot,
    ctx: StepContext,
    tools: Mapping[str, Callable[..., Any]],
) -> SubmitDecision:
    """Ưu tiên tín hiệu OTP trực tiếp. Đối soát Sổ khi chưa rõ kết quả giao dịch."""
    refs = snapshot.get("refs") or []
    if any("one-time-code" in r.get("autocomplete", "").lower().split() for r in refs):
        return {"category": "AUTH_HANDOFF_REQUIRED", "decision": "REQUIRE_HANDOFF",
                "reason": "Bàn giao ô xác thực cho chủ thẻ."}

    banner = " ".join(snapshot.get("alerts") or snapshot.get("statuses") or []) or ctx.get("last_banner", "")
    category = tools["triage"](banner)
    if category == "AUTH_HANDOFF_REQUIRED":
        return {"category": category, "decision": "REQUIRE_HANDOFF", "reason": "Cần chủ thẻ xác thực."}
    if category == "AMBIGUOUS_COMMIT":
        return _check_ledger(ctx, tools["read_orders"]())
    if category in ("FIXABLE_FORM_ERROR", "TRANSIENT_NOT_ACCEPTED"):
        if ctx.get("submit_count", 0) >= 2:
            return {"category": category, "decision": "ABORT_ERROR", "reason": "Đã thử lại một lần."}
        if category == "FIXABLE_FORM_ERROR":
            return {"category": category, "decision": "FIX_FORM_AND_RESUBMIT",
                    "reason": "Kiểm tra và điền lại toàn bộ biểu mẫu trước khi gửi."}
        return {"category": category, "decision": "RETRY_SUBMIT_ONCE",
                "reason": "Lệnh chưa được tiếp nhận, được thử lại một lần."}
    return {"category": "AMBIGUOUS_COMMIT", "decision": "ABORT_ERROR", "reason": "Kết quả không xác định."}
