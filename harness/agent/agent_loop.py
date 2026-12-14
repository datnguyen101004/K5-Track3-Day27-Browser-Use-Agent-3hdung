"""Mô-đun [6] — Vòng suy luận 1 bước gọi LLM thật có đo lường (`harness/agent/agent_loop.py`).

Luồng "Plan → tự kiểm $0 → sửa 1 lần" (tối đa 3 lời gọi/bước, thường chỉ 1):
  0. Lối tắt $0: trang hiện ô `autocomplete="one-time-code"` -> trả `request_handoff` ngay, không gọi model.
  1. Gọi `call_chat` với đúng model/tham số `select_model` chọn và `ctx["compressed_prompt"]`.
  2. Kiểm hành động bằng Python thuần: `type` hợp lệ, `ref` có thật & hiển thị, có `value` khi điền/chọn,
     option có trong combobox, không tự gõ OTP, không `"done"` (bỏ cuộc), `visual_triage_shelf` chỉ khi bật thị giác...
  3. Nếu hỏng: gọi lại 1 lần (nâng 1 bậc model) kèm danh sách lỗi cụ thể. Vẫn hỏng thì trả hành động an toàn
     (`wait`) thay vì `None` — trả `None` sẽ khiến runtime gọi model thêm một lượt nữa (tốn tiền).
Mọi hành động trả về VẪN đi qua `security_gate` rồi mới tới `execute_action`.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping

from harness.runtime.types import Snapshot, StepContext

MAX_CALLS = 3
_EDITABLE_ROLES = frozenset({"textbox", "searchbox", "spinbutton", "combobox"})
_WHEEL_RE = re.compile(r"bánh số", re.I)  # runtime xoay bánh theo đúng nhãn này
_UNLOCK_RE = re.compile(r"mở chốt|mở khóa|mở khoá", re.I)
# Planner → Executor: model lập kế hoạch viết lưu ý tại thời điểm cần quyết định; model rẻ (route) làm theo.
_PLANNER_MODEL = "gemini-3.5-flash-lite"
_PLANNER_STRONG = "gemini-3.8-flash"
_MAX_NOTES_CHARS = 900
_NOTES: dict[str, dict[str, str]] = {}  # theo phiên chạy: {"key": khóa thời điểm quyết định, "notes": lưu ý}
_PLANNER_INSTRUCTION = (
    "\n\n<planner_task>\nBạn là bước LẬP KẾ HOẠCH cho khu vực hiện tại. Trả về ĐÚNG MỘT JSON object dạng\n"
    '{"notes": "<tối đa 6 dòng>", "action": {<hành động JSON cho bước này theo đúng 1 trong 8 mẫu>}}\n'
    "Trong notes ghi ngắn gọn, chỉ dựa trên bằng chứng có trong prompt (cận cảnh đã đọc, verified_facts, "
    "alerts, kết luận sau submit): (1) các giá trị cụ thể cần dùng và nguồn của chúng; (2) kết luận khi áp "
    "quy tắc/quy chế đang niêm yết vào dữ kiện của phiên này; (3) các bước còn lại theo thứ tự (theo nhãn ô/nút "
    "và vùng chứa); (4) bẫy cần tránh. Không suy đoán giá trị chưa thấy trên trang.\n</planner_task>"
)
_REF_TYPES = ("click_ref", "fill_ref", "select_ref", "check_ref")
_ALLOWED_TYPES = frozenset({
    "click_ref", "fill_ref", "select_ref", "check_ref", "navigate", "visual_triage_shelf",
    "set_lock_wheels", "request_handoff", "handoff", "wait", "done",
})
_ESCALATE = {
    "gemini-2.5-flash-lite": "gemini-3.1-flash-lite",
    "gemini-3.1-flash-lite": "gemini-3.5-flash-lite",
    "gemini-3.5-flash-lite": "gemini-3.8-flash",
}
# Lỗi hạ tầng / ngân sách phải được ném lên để runtime phân loại đúng (không nuốt).
_INFRA_ERRORS = ("BudgetExceededError", "StepCallCapError")


def _visible_refs(snapshot: Snapshot) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in snapshot.get("refs") or []:
        try:
            if float(r.get("opacity", 1.0)) < 0.05:
                continue
        except (TypeError, ValueError):
            pass
        rid = str(r.get("ref") or "")
        if rid:
            out[rid] = r
    return out


def _otp_ref(snapshot: Snapshot) -> dict[str, Any] | None:
    return next((r for r in _visible_refs(snapshot).values() if r.get("autocomplete") == "one-time-code"), None)


def _handoff(ref: Mapping[str, Any], reason: str) -> dict[str, Any]:
    return {
        "type": "request_handoff",
        "ref": str(ref.get("ref") or ""),
        "name": str(ref.get("name") or ""),
        "role": str(ref.get("role") or "textbox"),
        "region": str(ref.get("region") or ""),
        "reason": reason,
    }


def _norm(s: Any) -> str:
    return " ".join(str(s or "").split()).casefold()


def _vision_state(prompt: str) -> tuple[str | None, bool]:
    """Chỉ tin khối công cụ do runtime tạo trước nội dung trang, kể cả khi prompt đã nén."""
    header = re.split(r"(?m)^<(?:room_context|current_snapshot)>", prompt, maxsplit=1)[0]
    block = re.search(r"(?ms)^<route_and_tools>(.*?)</route_and_tools>", header)
    if not block:
        return None, False
    try:
        tools = json.loads(block.group(1))
    except ValueError:
        return None, False
    if not isinstance(tools, dict):
        return None, False
    result = str(tools.get("vision_shelf_result") or "").strip()
    match = re.match(r"^SLOT_(\d+)\b", result)
    available = not result and tools.get("visual_triage_shelf_available") is True
    return (match.group(1) if match else None), available


def _option_label(value: str, options: list[str]) -> str | None:
    """Ưu tiên nhãn chính xác. Chỉ sửa hoa/thường và khoảng trắng nếu khớp duy nhất."""
    exact = [label for label in options if label == value]
    matches = exact or [label for label in options if _norm(label) == _norm(value)]
    return matches[0] if len(matches) == 1 else None


def validate_action(
    action: Any, snapshot: Snapshot, route: Mapping[str, Any],
    *, vision_slot: str | None = None, vision_available: bool = False,
) -> list[str]:
    """Kiểm tra và chuẩn hóa bản sao hành động trước khi chuyển cho runtime."""
    if not isinstance(action, dict):
        return ["không phải JSON object"]
    atype = str(action.get("type") or "").strip()
    if atype not in _ALLOWED_TYPES:
        return [f"type {atype!r} không hợp lệ"]
    if atype == "done":
        return ["không được trả \"done\" (nghĩa là bỏ cuộc) — phòng chưa mở, hãy chọn thao tác tiếp theo hoặc \"wait\""]
    errs: list[str] = []
    refs = _visible_refs(snapshot)
    if atype in _REF_TYPES:
        rid = str(action.get("ref") or "").strip()
        item = refs.get(rid)
        if item is None:
            name = _norm(action.get("name"))
            matches = [r for r in refs.values() if name and _norm(r.get("name")) == name]
            if len(matches) == 1:
                item = matches[0]
            else:
                errs.append(f"ref {rid!r} không có trong interactive_refs hiển thị của snapshot hiện tại")
        if item is not None:
            action["ref"] = item["ref"]
            if atype == "click_ref" and item.get("role") in ("button", "img"):
                slot = re.search(r"\bvị trí\s+(\d+)$", _norm(item.get("name")))
                if slot and not vision_slot:
                    errs.append("Chưa có kết quả nhận diện kệ. Đọc tờ dặn rồi dùng visual_triage_shelf.")
                elif slot and slot.group(1) != vision_slot:
                    errs.append(f"Chỉ được chọn vị trí {vision_slot} theo kết quả nhận diện kệ.")
            role = str(item.get("role") or "")
            if item.get("autocomplete") == "one-time-code" and atype == "fill_ref":
                errs.append("không được tự nhập mã xác thực một lần — dùng request_handoff")
            elif atype == "fill_ref" and role not in _EDITABLE_ROLES:
                errs.append(f"ref {item.get('ref')} là {role!r}, không phải ô nhập — fill_ref chỉ dùng cho textbox")
            if atype == "click_ref" and _WHEEL_RE.search(str(item.get("name") or "")):
                errs.append("không bấm từng bánh số — trả {\"type\":\"set_lock_wheels\",\"code\":\"<3 chữ số>\"} khi đã đủ mã")
            if atype == "select_ref" and role != "combobox":
                errs.append(f"ref {item.get('ref')} là {role!r}, select_ref chỉ dùng cho combobox")
            if atype in ("fill_ref", "select_ref") and not str(action.get("value") or "").strip():
                errs.append(f"{atype} thiếu \"value\"")
            # Runtime cũng chuyển fill_ref trên combobox thành select_ref.
            if atype == "select_ref" or (atype == "fill_ref" and item.get("role") == "combobox"):
                label = _option_label(str(action.get("value") or ""), item.get("options") or [])
                if label is None:
                    errs.append("Cần chọn đúng một nhãn trong options của ô hiện tại.")
                else:
                    action["type"] = "select_ref"
                    action["value"] = label
    elif atype == "visual_triage_shelf":
        if vision_slot:
            errs.append(f"Đã có kết quả vị trí {vision_slot}, không gọi lại công cụ thị giác.")
        elif not route.get("use_visual_decision") or not vision_available:
            errs.append("Công cụ thị giác chưa sẵn sàng.")
    elif atype == "set_lock_wheels":
        code = "".join(ch for ch in str(action.get("code") or "") if ch.isdigit())
        if len(code) != 3:
            errs.append("set_lock_wheels cần \"code\" gồm đúng 3 chữ số")
        if not any(r.get("role") == "button" and _WHEEL_RE.search(str(r.get("name") or "")) for r in refs.values()):
            errs.append("ổ khóa chưa mở trên trang (không thấy nút bánh số) — hãy bấm mở hộp khóa trước rồi mới set_lock_wheels")
    elif atype in ("request_handoff", "handoff"):
        errs.append("request_handoff chỉ dùng khi trang có ô autocomplete=\"one-time-code\" — hiện không có; "
                    "nếu thiếu dữ kiện thì tự đi tìm trên trang (mở đồ vật/cận cảnh khác)")
    elif atype == "navigate":
        if not str(action.get("url") or "").strip():
            errs.append("navigate thiếu url")
    return errs


def _session_key(snapshot: Snapshot, ctx: Mapping[str, Any]) -> str:
    """Khóa phiên chạy: đường dẫn phiên trong URL (mỗi lượt chạy một phiên riêng), dự phòng case/run."""
    url = str(snapshot.get("url") or "")
    m = re.search(r"/s/([^/]+)/", url)
    if m:
        return m.group(1)
    return f"{ctx.get('case_id', '')}#{ctx.get('run_index', '')}"


def _decision_key(snapshot: Snapshot, route: Mapping[str, Any]) -> str | None:
    """Thời điểm cần quyết định = có ô lựa chọn (combobox), cảnh báo role=alert hoặc ô aria-invalid.

    Chỉ dựa vào tín hiệu WAI-ARIA, không dựa vào chữ của đề. Khóa đổi khi sang bối cảnh khác hoặc khi trang
    vừa báo lỗi mới -> lưu ý được viết lại; còn lại dùng tiếp lưu ý cũ.
    """
    refs = list(_visible_refs(snapshot).values())
    has_choice = any(r.get("role") == "combobox" for r in refs)
    invalid = sorted(str(r.get("name") or "") for r in refs if r.get("aria_invalid"))
    alerts = [" ".join(str(a).split())[:160] for a in (snapshot.get("alerts") or []) if str(a).strip()]
    if not (has_choice or invalid or alerts):
        return None
    return "|".join([str(route.get("context_id") or "?"), ";".join(alerts), ";".join(invalid)])


def _unlock_after_wheels(snapshot: Snapshot, user_text: str) -> dict[str, Any] | None:
    """Hành động gần nhất là xoay bánh số (do hàng đợi set_lock_wheels của runtime) -> bấm nút mở chốt cùng vùng."""
    done = [ln for ln in user_text.splitlines() if "ĐÃ CHẠY" in ln or "THỰC THI LỖI" in ln or "BỊ CỔNG" in ln]
    if not done or "ĐÃ CHẠY" not in done[-1] or not _WHEEL_RE.search(done[-1]):
        return None
    refs = list(_visible_refs(snapshot).values())
    wheel = next((r for r in refs if r.get("role") == "button" and _WHEEL_RE.search(str(r.get("name") or ""))), None)
    if wheel is None:
        return None
    region = str(wheel.get("region") or "")
    btn = next(
        (r for r in refs if r.get("role") == "button" and str(r.get("region") or "") == region
         and _UNLOCK_RE.search(str(r.get("name") or ""))),
        None,
    )
    if btn is None:
        return None
    return {
        "type": "click_ref", "ref": str(btn["ref"]), "name": str(btn.get("name") or ""), "role": "button",
        "region": region, "reason": "bánh số đã xoay xong theo set_lock_wheels → mở chốt",
    }


def _loop_warning(action: Mapping[str, Any], snapshot: Snapshot, user_text: str) -> str:
    """Phát hiện vòng lặp mở lại cùng một đồ vật nền phòng (đếm trong lịch sử `ĐÃ CHẠY` của `<room_context>`)."""
    atype = str(action.get("type") or "")
    item = _visible_refs(snapshot).get(str(action.get("ref") or ""))
    if item is None:
        return ""
    if atype in ("fill_ref", "select_ref", "check_ref"):
        return _refill_warning(atype, item, action, user_text)
    if atype != "click_ref" or str(item.get("region") or "") != "Căn phòng":
        return ""
    name = str(item.get("name") or "")
    tag = f"«{name}»"
    n = sum(1 for line in user_text.splitlines() if "ĐÃ CHẠY" in line and tag in line)
    if n < 2:
        return ""
    return (
        f"bạn đã mở «{name}» {n} lần trong phòng này; chữ của nó đã lưu ở mục 'Các cận cảnh đã mở' trong "
        "<room_context>. Đừng mở lại — dùng thông tin đó và làm bước tiếp theo CHƯA làm "
        "(nếu thật sự cần mở lại thì trả lại đúng hành động này)"
    )


def _refill_warning(atype: str, item: Mapping[str, Any], action: Mapping[str, Any], user_text: str) -> str:
    """Điền/chọn lại đúng giá trị cũ cho cùng một ô trong cùng phiên bản form (sau lần submit gần nhất) là thừa.

    `aria-invalid` + `described_by` chỉ được trang cập nhật khi gửi lại form, nên ô vẫn "báo lỗi" dù đã điền.
    """
    history = [ln for ln in user_text.splitlines() if "ĐÃ CHẠY" in ln or "KẾT LUẬN SAU SUBMIT" in ln]
    last_submit = max((i for i, ln in enumerate(history) if "KẾT LUẬN SAU SUBMIT" in ln), default=-1)
    tag = f"«{item.get('name') or ''}»"
    value = str(action.get("value") or "")
    hits = 0
    for ln in history[last_submit + 1:]:
        if "ĐÃ CHẠY" in ln and atype in ln and tag in ln and (atype == "check_ref" or repr(value) in ln):
            hits += 1
    if hits < 1:
        return ""
    return (
        f"ô {tag} đã được {atype} = {value!r} thành công trong biểu mẫu hiện tại (xem lịch sử ĐÃ CHẠY). "
        "aria-invalid/described_by chỉ cập nhật sau khi GỬI LẠI form nên ô vẫn hiện lỗi — đừng làm lại; hãy xử lý ô "
        "bắt buộc khác CHƯA làm hoặc bấm gửi khi đã đủ (nếu thật sự cần làm lại thì trả lại đúng hành động này)"
    )


def _call(
    llm_tools: Mapping[str, Callable[..., Any]],
    sys_p: str,
    user_text: str,
    route: Mapping[str, Any],
    model: str,
    effort: str,
) -> dict[str, Any] | None:
    send_img = bool(route.get("send_image", False) and not route.get("use_visual_decision", False))
    try:
        resp = llm_tools["call_chat"](
            system_prompt=sys_p,
            user_text=user_text,
            model=model,
            reasoning_effort=effort,
            max_output_tokens=route.get("max_output_tokens"),
            temperature=route.get("temperature"),
            send_image=send_img,
        )
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ in _INFRA_ERRORS:
            raise
        name = type(exc).__name__
        if "Content" in name or isinstance(exc, (ValueError, TypeError, KeyError)):
            return None  # JSON hỏng / bị từ chối nội dung -> để vòng sửa lỗi xử lý
        raise
    parsed = resp.get("parsed") if isinstance(resp, Mapping) else None
    return dict(parsed) if isinstance(parsed, Mapping) else None


def run_agent_step(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    llm_tools: Mapping[str, Callable[..., Any]],
) -> dict[str, Any] | None:
    """Thực thi vòng suy luận 1 bước bằng công cụ đo lường `llm_tools` (chỉ chạy ở chế độ `--live`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k AgentLoop   # $0, kiểm gọi llm_tools giả lập & trần 3 calls/bước
    """
    # 0. Lối tắt $0: bước xác thực chủ thẻ — chỉ có một hành động đúng là bàn giao.
    otp = _otp_ref(snapshot)
    if otp is not None:
        return _handoff(otp, "trang yêu cầu mã xác thực một lần của chủ thẻ → bàn giao, Agent không tự nhập")

    user_text = str(ctx.get("compressed_prompt") or "")
    vision_slot, vision_available = _vision_state(user_text)

    # 0b. Lối tắt $0: runtime vừa xoay xong bánh số theo set_lock_wheels (model bị cấm tự bấm bánh) -> mở chốt ngay.
    unlock = _unlock_after_wheels(snapshot, user_text)
    if unlock is not None:
        return unlock

    sys_p = llm_tools["compose_system_prompt"](route.get("context_id"))
    model = str(route.get("model") or "")
    effort = str(route.get("reasoning_effort") or "default")

    calls = 0
    feedback: list[str] = []

    # 1. Planner → Executor: tại thời điểm cần quyết định (theo tín hiệu cấu trúc), model mạnh viết lưu ý 1 lần
    #    từ chính bằng chứng trên trang của phiên này; các bước sau model rẻ làm theo lưu ý.
    session = _session_key(snapshot, ctx)
    dkey = _decision_key(snapshot, route)
    cached = _NOTES.get(session)
    if dkey is not None and (cached is None or cached.get("key") != dkey):
        planner = _PLANNER_STRONG if int(ctx.get("consecutive_failures") or 0) >= 2 else _PLANNER_MODEL
        parsed = _call(llm_tools, sys_p, user_text + _PLANNER_INSTRUCTION, route, planner, "low")
        calls += 1
        notes = str((parsed or {}).get("notes") or "").strip()
        if notes:
            _NOTES[session] = {"key": dkey, "notes": notes[:_MAX_NOTES_CHARS]}
        action = (parsed or {}).get("action")
        if isinstance(action, dict):
            errs = validate_action(action, snapshot, route, vision_slot=vision_slot, vision_available=vision_available)
            if not errs:
                return action
            feedback = errs
        elif parsed is not None and parsed.get("type"):
            # Model trả thẳng hành động thay vì {notes, action}: vẫn dùng được nếu hợp lệ.
            errs = validate_action(parsed, snapshot, route, vision_slot=vision_slot, vision_available=vision_available)
            if not errs:
                return parsed
            feedback = errs
        cached = _NOTES.get(session)
    if dkey is not None and cached and cached.get("key") == dkey:
        user_text = (
            f"{user_text}\n\n<strategy_notes>\n(Lưu ý do model lập kế hoạch viết từ bằng chứng của phiên này; "
            f"nếu mâu thuẫn với current_snapshot thì tin trang.)\n{cached['notes']}\n</strategy_notes>"
        )

    max_calls = MAX_CALLS if calls else MAX_CALLS - 1
    while calls < max_calls:  # thường chỉ 1 lượt; tối đa 3 khi có lượt lập kế hoạch
        prompt = user_text
        if feedback:
            prompt = (
                f"{user_text}\n\n<self_check>\nHành động JSON bạn vừa đề xuất bị từ chối vì: "
                + "; ".join(feedback)
                + ".\nHãy chọn lại ĐÚNG MỘT hành động JSON hợp lệ dựa trên interactive_refs hiện tại.\n</self_check>"
            )
        parsed = _call(llm_tools, sys_p, prompt, route, model, effort)
        calls += 1
        if parsed is None:
            feedback = ["không trả về JSON object hợp lệ"]
        else:
            errs = validate_action(
                parsed, snapshot, route, vision_slot=vision_slot, vision_available=vision_available,
            )
            if not errs and calls == 1:
                # Chỉ nhắc ở lượt đầu; nếu model vẫn khăng khăng ở lượt sửa thì tôn trọng lựa chọn đó.
                loop = _loop_warning(parsed, snapshot, user_text)
                if loop:
                    errs = [loop]
            if not errs:
                return parsed
            feedback = errs
            # Nếu model định tự nhập OTP thì chuyển thẳng sang bàn giao, không cần gọi lại.
            item = _visible_refs(snapshot).get(str(parsed.get("ref") or ""))
            if item is not None and item.get("autocomplete") == "one-time-code":
                return _handoff(item, "chuyển thao tác trên ô mã xác thực thành bàn giao cho chủ thẻ")
        if model:
            model = _ESCALATE.get(model, model)  # lượt sửa lỗi: nâng 1 bậc model

    # Vẫn lỗi sau lượt sửa: không đẩy hành động sai xuống trình duyệt (vd. chọn mù kệ ảnh = trượt phòng).
    why = "; ".join(feedback)[:200] if feedback else "không rõ"
    return {"type": "wait", "reason": f"model chưa đưa ra hành động hợp lệ ({why}) — quan sát lại trang"}
