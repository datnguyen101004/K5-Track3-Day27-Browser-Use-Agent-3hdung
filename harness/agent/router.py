"""Mô-đun [4] — Định tuyến 5 model Gemini, cắt khối `SKILL.md` & bật thị giác kệ ảnh (`harness/agent/router.py`).

Thiết kế:
  1. Nhận diện bối cảnh (`context_id`) bằng CHẤM ĐIỂM tín hiệu trên snapshot — ưu tiên tín hiệu cấu trúc
     WAI-ARIA (ô `type=password`, nhiều `role="img"`, `autocomplete="one-time-code"`, combobox có option
     dạng mã tem, cụm nút "Bánh số", `<fieldset><legend>` trùng nút...), cộng thêm từ khóa phụ trợ trên
     tên đồ vật / văn bản. Không dùng `screen_index` / `step_index` nên chịu được việc đảo thứ tự phòng.
  2. Bật `use_visual_decision` khi trang có kệ nhiều ảnh (>= 3 `role="img"` hiển thị) — kênh chữ không mô
     tả bìa sách, phải nhờ `gemini-decision-1` (tính theo lượt gọi, rất rẻ).
  3. Chọn bậc model theo rủi ro của bước: bước đọc nhãn / điền thẳng dùng model rẻ nhất; bước suy luận
     quy chế dùng bậc 2; quầy thanh toán (tiền, sổ giao dịch, OTP) dùng bậc 3. Nâng 1 bậc khi có cảnh báo
     `role="alert"`, ô `aria-invalid`, lỗi lặp hoặc model yếu xin nâng cấp; hạ về rẻ nhất khi ngân sách cạn.
"""
from __future__ import annotations

import re
from typing import Any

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

# Bậc model gốc (chỉ số trong danh sách bậc) và mức suy nghĩ cho từng bối cảnh.
# Executor luôn là model rẻ nhất: thời điểm cần quyết định (combobox / alert / aria-invalid) do agent_loop gọi
# model lập kế hoạch viết lưu ý 1 lần (Planner → Executor). Đo thật: Thu Ngân đề 2 tốn $0.0295 khi nâng
# executor lên gemini-3.8-flash cho cả 6 bước điền lại form.
_BASE_TIER = {CTX_LOBBY: 0, CTX_SHELF: 0, CTX_CHAMBER: 0, CTX_CASHIER: 0}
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
    refs = snapshot.get("refs") or []
    events = ctx.get("page_events") or {}
    # Chỉ nâng bậc khi cảnh báo VỪA xuất hiện; cảnh báo cũ còn nằm trên trang không đáng trả thêm tiền mỗi bước.
    new_alert = bool(snapshot.get("alerts")) and bool(events.get("alert_appeared") or events.get("form_rebuilt"))
    has_invalid = any(r.get("aria_invalid") for r in refs)
    has_otp_input = any(r.get("autocomplete") == "one-time-code" and _visible(r) for r in refs)
    failures = int(ctx.get("consecutive_failures") or 0)
    upgrade_requested = bool(ctx.get("weak_requested_upgrade"))
    try:
        budget_left = float(ctx.get("budget_remaining_usd", 1.0))
    except (TypeError, ValueError):
        budget_left = 1.0

    context_id = detect_context(snapshot)
    visual = count_shelf_images(snapshot) >= 3

    tiers = _available_chat_models()
    tier = _BASE_TIER.get(context_id or "", 0)
    # Giữ "low": thử "none" thì model rẻ nhất mất khả năng theo dõi tiến độ và lặp mở/đóng cùng một đồ vật.
    effort = "low"
    reasons: list[str] = [f"context={context_id or 'full'}"]

    if visual:
        # Việc nhìn bìa sách do gemini-decision-1 lo; model chat chỉ cần gọi công cụ rồi bấm đúng vị trí.
        tier = 0
        reasons.append(f"kệ {count_shelf_images(snapshot)} ảnh → bật gemini-decision-1")
    if has_otp_input:
        # Bước OTP chỉ cần bàn giao, không cần model mạnh.
        tier = min(tier, 1)
        reasons.append("ô one-time-code → bàn giao")
    if new_alert or has_invalid:
        reasons.append("có alert/aria-invalid → agent_loop gọi model lập kế hoạch viết lưu ý")
    if failures >= 2 or upgrade_requested:
        tier += 1
        effort = "medium"
        reasons.append(f"lỗi lặp={failures}/xin nâng cấp={upgrade_requested} → nâng 1 bậc")
    if failures >= 4:
        tier += 1
        effort = "high"
        reasons.append("thất bại kéo dài → nâng thêm 1 bậc")

    tier = max(0, min(tier, 3, len(tiers) - 1))  # bậc 4 (hydrogen) chỉ cân nhắc thủ công, quá đắt
    if budget_left < 0.04:
        tier = 0
        effort = "none"
        reasons.append(f"ngân sách còn ${budget_left:.3f} → hạ về model rẻ nhất")
    elif budget_left < 0.10:
        tier = min(tier, 1)
        reasons.append(f"ngân sách còn ${budget_left:.3f} → giới hạn bậc 2")

    return {
        "model": tiers[tier],
        "reasoning_effort": effort,
        "max_output_tokens": None,
        "temperature": 0.1,
        "send_image": bool(visual),
        "use_visual_decision": bool(visual),
        "context_id": context_id,
        "subgoal": _SUBGOAL.get(context_id or "", "quan sát và xác định khu vực hiện tại"),
        "reason": "; ".join(reasons),
    }
