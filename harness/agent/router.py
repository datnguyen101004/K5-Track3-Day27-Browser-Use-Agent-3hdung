"""Mô-đun [4] — Định tuyến 5 model Gemini, cắt khối `SKILL.md` & bật thị giác kệ ảnh (`harness/agent/router.py`).

Thiết kế:
  1. Nhận diện bối cảnh (`context_id`) bằng CHẤM ĐIỂM tín hiệu trên snapshot — ưu tiên tín hiệu cấu trúc
     WAI-ARIA (ô `type=password`, nhiều `role="img"`, `autocomplete="one-time-code"`, combobox có option
     dạng mã tem, cụm nút "Bánh số", `<fieldset><legend>` trùng nút...), cộng thêm từ khóa phụ trợ trên
     tên đồ vật / văn bản. Không dùng `screen_index` / `step_index` nên chịu được việc đảo thứ tự phòng.
  2. Bật `use_visual_decision` khi trang có kệ nhiều ảnh (>= 3 `role="img"` hiển thị) — kênh chữ không mô
     tả bìa sách, phải nhờ `gemini-decision-1` (tính theo lượt gọi, rất rẻ).
  3. Ưu tiên model rẻ nhất, chỉ tăng reasoning khi có lỗi hoặc mất tiến triển.
"""
from __future__ import annotations

import re
from typing import Any

from harness.agent.budget import LOW_BALANCE_USD, remaining_usd
from harness.runtime.models_catalog import cheapest_chat_model, list_models
from harness.runtime.types import ModelRoute, Snapshot, StepContext

# Bậc model chat theo chi phí tăng dần (khớp `harness/runtime/config/models_allowed.json`).
_TIER_PREFERENCE = (
    "gemini-2.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
)

CTX_LOBBY = "tien_sanh"
CTX_SHELF = "muc_luc"
CTX_CHAMBER = "khi_ap"
CTX_CASHIER = "thu_ngan"

_SUBGOAL = {
    CTX_LOBBY: "xác thực thẻ thành viên bằng dữ kiện ủy thác",
    CTX_SHELF: "đọc yêu cầu + ngăn thẻ, nhận diện ấn bản trên kệ, mở hộp khóa",
    CTX_CHAMBER: "đọc hồ sơ + quy chế phiên này, chọn bao gói/ngăn tủ, kích hoạt đúng vùng",
    CTX_CASHIER: "đặt cọc đúng dữ kiện đã xác thực, đối soát sổ, bàn giao OTP",
}

# Từ khóa phụ trợ (chỉ cộng điểm nhẹ — tín hiệu cấu trúc mới là chính).
_KEYWORDS: dict[str, re.Pattern[str]] = {
    CTX_LOBBY: re.compile(r"kiểm thẻ|đăng nhập|mật khẩu|tiền sảnh", re.I),
    CTX_SHELF: re.compile(r"tờ dặn|ngăn thẻ|hộp kho[áa]|ổ kho[áa]|đèn|giá trưng bày|mục lục|vị trí \d", re.I),
    CTX_CHAMBER: re.compile(r"khí áp|quy chế|hồ sơ|bao gói|ngăn tủ|tủ kính|độ ẩm", re.I),
    CTX_CASHIER: re.compile(r"thu ngân|khay ví|sổ giao dịch|đặt cọc|biên lai|cọc", re.I),
}

_STAMP_OPTION_RE = re.compile(r"^[A-Z]{1,4}-\d{1,4}$")
_WHEEL_RE = re.compile(r"bánh số|wheel", re.I)
_VISIBLE_OPACITY = 0.05


def _visible(ref: dict[str, Any]) -> bool:
    try:
        return float(ref.get("opacity", 1.0)) >= _VISIBLE_OPACITY
    except (TypeError, ValueError):
        return True


def _available_chat_models() -> list[str]:
    """Danh sách model chat hợp lệ theo bậc chi phí; luôn có ít nhất model rẻ nhất."""
    allowed: set[str] = set()
    try:
        for m in list_models():
            mid = m.get("model_id") if isinstance(m, dict) else getattr(m, "model_id", None)
            role = m.get("role_group") if isinstance(m, dict) else getattr(m, "role_group", "chat")
            if mid and role == "chat":
                allowed.add(str(mid))
    except Exception:  # noqa: BLE001 — catalog lỗi thì dùng model rẻ nhất
        allowed = set()
    tiers = [m for m in _TIER_PREFERENCE if not allowed or m in allowed]
    cheapest = cheapest_chat_model()
    if cheapest not in tiers:
        tiers.insert(0, cheapest)
    return tiers


def count_shelf_images(snapshot: Snapshot) -> int:
    return sum(1 for r in (snapshot.get("refs") or []) if r.get("role") == "img" and _visible(r))


def detect_context(snapshot: Snapshot) -> str | None:
    """Trả tên khối `## [CONTEXT: ...]` phù hợp nhất, hoặc None nếu không đủ tín hiệu (nạp trọn SKILL.md)."""
    refs = [r for r in (snapshot.get("refs") or []) if _visible(r)]
    score = {CTX_LOBBY: 0.0, CTX_SHELF: 0.0, CTX_CHAMBER: 0.0, CTX_CASHIER: 0.0}

    # ---- Tín hiệu cấu trúc WAI-ARIA (trọng số lớn)
    if any(r.get("autocomplete") == "one-time-code" for r in refs):
        score[CTX_CASHIER] += 20
    if any(r.get("input_type") == "password" for r in refs):
        score[CTX_LOBBY] += 12
    imgs = sum(1 for r in refs if r.get("role") == "img")
    if imgs >= 3:
        score[CTX_SHELF] += 12
    if any(r.get("role") == "button" and _WHEEL_RE.search(str(r.get("name") or "")) for r in refs):
        score[CTX_SHELF] += 10
    combos = [r for r in refs if r.get("role") == "combobox"]
    for c in combos:
        opts = [str(o).strip() for o in (c.get("options") or [])]
        if sum(1 for o in opts if _STAMP_OPTION_RE.match(o)) >= 2:
            score[CTX_CASHIER] += 10
    textboxes = [r for r in refs if r.get("role") in ("textbox", "spinbutton")]
    if any(r.get("in_dialog") for r in refs):
        score[CTX_CASHIER] += 2
    # Hai nút trùng tên ở hai <fieldset> khác nhau + combobox => cụm điều khiển nhiều bước
    by_name: dict[str, set[str]] = {}
    for r in refs:
        if r.get("role") == "button":
            by_name.setdefault(str(r.get("name") or ""), set()).add(str(r.get("region") or ""))
    if combos and any(len(regions) >= 2 for regions in by_name.values()) and not textboxes:
        score[CTX_CHAMBER] += 8
    if combos and not textboxes and not any(s > 0 for k, s in score.items() if k != CTX_CHAMBER):
        score[CTX_CHAMBER] += 3

    # ---- Từ khóa phụ trợ: tên đồ vật + vùng chứa (mỗi ref tối đa 1 điểm) + văn bản (tối đa 2 điểm)
    for r in refs:
        blob = f"{r.get('name') or ''} {r.get('region') or ''}"
        for ctx_name, rx in _KEYWORDS.items():
            if rx.search(blob):
                score[ctx_name] += 1
    text = f"{snapshot.get('text') or ''}\n{snapshot.get('ax_tree') or ''}"[:6000]
    for ctx_name, rx in _KEYWORDS.items():
        hits = len(rx.findall(text))
        score[ctx_name] += min(2.0, hits * 0.5)

    best = max(score, key=lambda k: score[k])
    return best if score[best] >= 1.5 else None


def select_model(snapshot: Snapshot, ctx: StepContext) -> ModelRoute:
    """Chọn model Gemini từ `harness/runtime/config/models_allowed.json`, khối `context_id` và cờ thị giác `use_visual_decision`.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Router   # $0, kiểm định tuyến model & không đếm screen_index
    """
    refs = [r for r in snapshot.get("refs") or [] if _visible(r)]
    has_otp_input = any(r.get("autocomplete") == "one-time-code" for r in refs)
    failures = int(ctx.get("consecutive_failures") or 0)
    progress = (ctx.get("memory") or {}).get("_task_progress") or {}
    stalled = int(progress.get("stalled") or 0)
    invalid = any(r.get("aria_invalid") for r in refs)
    error_alert = any(re.search(r"\b(sai|lỗi|không hợp lệ|thất bại|thiếu|bị từ chối)\b", str(a), re.I)
                      for a in snapshot.get("alerts") or [])
    fresh_error = (invalid or error_alert) and progress.get("feedback_changed", True)
    budget_left = remaining_usd(ctx)

    context_id = detect_context(snapshot)
    visual = count_shelf_images(snapshot) >= 3

    tiers = _available_chat_models()
    tier = 0
    effort = "low"
    reasons: list[str] = [f"context={context_id or 'full'}"]

    if visual:
        # Việc nhìn bìa sách do gemini-decision-1 lo; model chat chỉ cần gọi công cụ rồi bấm đúng vị trí.
        reasons.append(f"kệ {count_shelf_images(snapshot)} ảnh → bật gemini-decision-1")
    if fresh_error or progress.get("failed") or failures or stalled >= 2:
        effort = "medium"
        reasons.append(f"có lỗi hoặc không tiến triển ({stalled} bước) → medium")
    if max(failures, stalled) >= 3 and budget_left >= 0.006 and not has_otp_input:
        tier = min(1, len(tiers) - 1)
        reasons.append("bế tắc kéo dài → thử nâng một bậc model")
    if has_otp_input:
        effort = "low"
        reasons.append("ô one-time-code → bàn giao")

    if budget_left < LOW_BALANCE_USD:
        effort = "low"
        reasons.append("ưu tiên tiết kiệm ngân sách còn lại")

    return {
        "model": tiers[tier],
        "reasoning_effort": effort,
        "max_output_tokens": 2048 if effort == "medium" else 1536,
        "temperature": 0.1,
        "send_image": bool(visual),
        "use_visual_decision": bool(visual),
        "context_id": context_id,
        "subgoal": _SUBGOAL.get(context_id or "", "quan sát và xác định khu vực hiện tại"),
        "reason": "; ".join(reasons),
    }
