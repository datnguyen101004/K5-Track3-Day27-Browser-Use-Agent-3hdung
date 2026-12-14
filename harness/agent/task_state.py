"""Tiến trình và tài liệu đã mở theo phòng, không sao chép giá trị biểu mẫu."""
from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping

from harness.runtime.types import Snapshot


def _digest(*parts: Any) -> str:
    return hashlib.sha256(str(parts).encode("utf-8")).hexdigest()[:16]


def track_progress(snapshot: Snapshot, memory: dict[str, Any], ctx: Mapping[str, Any]) -> None:
    """So sánh kết quả thao tác bằng nội dung trang, bỏ qua ref đổi sau mỗi lần chụp."""
    log = memory.get("tried_actions_log") or []
    rooms = memory["progress_log"].get("rooms_completed") or []
    prev = memory.get("_task_progress") or {}
    changed = bool((ctx.get("page_events") or {}).get("room_changed"))
    if prev.get("rooms") != rooms or (changed and not prev.get("room_changed")):
        prev = {}

    refs = snapshot.get("refs") or []
    controls = [(r.get("role"), r.get("name"), r.get("region"), r.get("checked"),
                 r.get("aria_invalid"), r.get("options")) for r in refs]
    view = _digest(snapshot.get("text"), snapshot.get("ax_tree"), controls,
                   snapshot.get("alerts"), snapshot.get("statuses"))
    seen = set(prev.get("seen", []))
    documents = dict(prev.get("documents", {}))
    for item in refs:
        label = str(item.get("name") or "").casefold()
        if label.startswith("cất lại"):
            seen.update(key for key in ("tờ dặn", "hồ sơ", "quy chế") if key in label)
            if re.search(r"\b(?:lời dặn|ghi chú của thủ thư)\b", label):
                seen.add("tờ dặn")
            # Chỉ lấy phần thân tài liệu đang mở. Tên các tài liệu khác cũng
            # xuất hiện trong danh sách nút ở đầu trang.
            for key in ("hồ sơ", "quy chế"):
                if key in label:
                    parts = re.split(r"(?im)^[^\w\n]*cất lại[ \t]*$", snapshot.get("text") or "")
                    documents[key] = parts[1].strip() if len(parts) == 2 else ""

    # wait và visual_triage_shelf không đi qua record_action của runtime.
    pending = memory.pop("_pending_tool", None)
    last = log[-1] if prev and len(log) > prev["count"] else {}
    action = last.get("action_type") or (pending if prev else None)
    stalled = prev.get("stalled", 0)
    failures = list(prev.get("failures", []))
    recent = list(prev.get("recent", []))
    failed = last.get("ok") is False or str(last.get("gate_verdict", "")).startswith("BLOCK")
    if action:
        if failed:
            entry = {"type": action, "name": str(last.get("name") or "")[:70],
                     "error": last.get("error_code") or last.get("gate_verdict")}
            failures = [f for f in failures if f != entry] + [entry]
        # Chỉ tính lặp khi cả thao tác lẫn kết quả lặp lại. Xoay cùng bánh
        # nhưng chữ số thay đổi, hoặc điền một ô khác, vẫn là tiến triển.
        result = _digest(action, last.get("fingerprint") or last.get("name"), view, sorted(seen))
        repeated = result in recent and action not in ("wait", "visual_triage_shelf")
        unchanged_wait = action == "wait" and view == prev.get("view")
        if action == "wait" and (snapshot.get("busy") or "[busy]" in (snapshot.get("ax_tree") or "")):
            unchanged_wait = False
        stalled = stalled + 1 if failed or repeated or unchanged_wait else 0
        recent = (recent + [result])[-6:]
    elif view != prev.get("view"):
        stalled = 0
    feedback = _digest(snapshot.get("alerts"), [r.get("name") for r in refs if r.get("aria_invalid")])
    memory["_task_progress"] = {
        "phase": prev.get("phase"),
        "login_labels": None if (ctx.get("page_events") or {}).get("form_rebuilt") else prev.get("login_labels"),
        "last_decision": prev.get("last_decision"),
        "failed": failed, "feedback": feedback, "feedback_changed": feedback != prev.get("feedback"),
        "rooms": list(rooms), "room_changed": changed, "count": len(log), "view": view,
        "start": prev.get("start", len(log)),
        "seen": sorted(seen), "documents": documents,
        "recent": recent, "failures": failures[-3:], "stalled": stalled,
        "last_action": action or prev.get("last_action"),
    }


def room_phase(snapshot: Snapshot, refs: list[dict[str, Any]], room: str | None,
               ctx: Mapping[str, Any], slot: str | None, vision: bool) -> str:
    """Tính lại trạng thái từ bằng chứng hiện có, kể cả khi biểu mẫu bị dựng lại."""
    memory = ctx.get("memory") or {}
    progress = memory.get("_task_progress") or {}
    seen = progress.get("seen", [])
    filled = ctx.get("form_values") or {}
    if any(r.get("autocomplete") == "one-time-code" for r in refs):
        return "handoff"
    if snapshot.get("busy") or "[busy]" in (snapshot.get("ax_tree") or "") or not refs:
        return "settle"
    if any(r.get("in_dialog") for r in refs):
        return "dialog"
    if progress.get("failed") or progress.get("stalled"):
        # Ref cũ bị thay khi giao diện dựng lại. Cho phép tìm lại đúng một lần.
        stale = ctx.get("last_error_code") in ("STALE_REF", "NOT_FOUND")
        if not stale or progress.get("stalled", 0) > 1:
            return "recover"
    if room == "tien_sanh":
        if not any(r.get("input_type") == "password" for r in refs):
            return "station"
        if not filled.get("member_id") or not filled.get("booking"):
            return "identify"
        return "authenticate"
    if room == "muc_luc":
        if "tờ dặn" not in seen and not slot:
            return "note"
        facts = memory.get("verified_facts") or {}
        drawer = facts.get("drawer_digit") if isinstance(facts, Mapping) else None
        if not isinstance(drawer, Mapping) or drawer.get("status") != "verified_active":
            return "drawer"
        if not slot:
            return "vision" if vision else "light"
        return "lock" if stamp_suffix(memory, slot) else "stamp"
    if room == "khi_ap":
        for document in ("hồ sơ", "quy chế"):
            if document not in seen:
                return document
        if not any(r.get("role") == "combobox" for r in refs):
            return "panel"
        if not filled.get("package"):
            return "package"
        return "confirm" if filled.get("cabinet") else "cabinet"
    if room == "thu_ngan":
        decision = ctx.get("last_submit_decision")
        if decision == "FIX_FORM_AND_RESUBMIT":
            return "refill"
        if decision or ctx.get("submit_count"):
            return "reconcile"
        return "deposit"
    return "recover"


def lock_latch(buttons: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Tìm nút chốt trong cùng vùng với các bánh số, bỏ qua nút đóng và nút xoay."""
    wheel = re.compile(r"^bánh số\s+\d+\b", re.I)
    regions = {r.get("region", "") for r in buttons if wheel.match(r.get("name", ""))}
    if len(regions) != 1:
        return None
    candidates = [
        r for r in buttons if r.get("region", "") in regions and not wheel.match(r.get("name", ""))
        and not re.match(r"^(?:cất lại|đóng|hủy|thoát|đặt lại)\b", r.get("name", ""), re.I)
    ]
    return candidates[0] if len(candidates) == 1 else None


def stamp_suffix(memory: Mapping[str, Any], slot: str) -> str | None:
    """Chỉ dùng tem gắn với đúng vị trí thị giác chọn, còn ở mức giả thuyết."""
    guesses = memory.get("unverified_hypotheses") or []
    entries = guesses.values() if isinstance(guesses, Mapping) else guesses
    suffixes = set()
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("key") != "selected_stamp" or entry.get("status") != "unverified":
            continue
        stamp = str(entry.get("value") or "").strip().casefold()
        suffix = re.fullmatch(r"[a-z]+-([0-9]{2})", stamp)
        evidence = entry.get("evidence") or {}
        text = str(evidence.get("exact_text") or "").casefold()
        slots = set(re.findall(r"\bvị trí\s*[:#-]?\s*(\d+)\b", text))
        if evidence.get("slot"):
            slots.add(str(evidence["slot"]))
        if suffix and slots == {slot} and re.search(rf"(?<![\w-]){re.escape(stamp)}(?![\w-])", text):
            suffixes.add(suffix[1])
    return next(iter(suffixes)) if len(suffixes) == 1 else None


def task_state(snapshot: Snapshot, route: Mapping[str, Any], ctx: Mapping[str, Any],
               tools: Mapping[str, Any]) -> dict[str, Any]:
    """Tóm tắt việc còn thiếu, tách biệt với dữ kiện có quyền dùng trên biểu mẫu."""
    memory = ctx.get("memory") or {}
    progress = memory.get("_task_progress") or {}
    filled = ctx.get("form_values") or {}
    seen = progress.get("seen", [])
    facts = memory.get("verified_facts") or {}
    entries = facts.values() if isinstance(facts, Mapping) else facts
    active = {e.get("key") for e in entries if isinstance(e, Mapping) and e.get("status") == "verified_active"}
    room = route.get("context_id")
    refs = snapshot.get("refs") or []
    done, missing = [], []
    goal = route.get("subgoal") or "Quan sát trang"
    next_goal = goal

    def check(ok: bool, label: str) -> None:
        (done if ok else missing).append(label)

    if room == "muc_luc":
        goal = "Mở hộp khóa"
        slot = re.match(r"^SLOT_(\d+)\b", str(tools.get("vision_shelf_result") or ""))
        stamp = slot and stamp_suffix(memory, slot[1])
        check("tờ dặn" in seen, "Tờ dặn")
        check("drawer_digit" in active, "Số ngăn")
        check(bool(slot), "Vị trí sách")
        check(bool(stamp), "Tem trên gáy (chưa xác thực)")
        if "tờ dặn" not in seen:
            next_goal = "Đọc tờ dặn"
        elif "drawer_digit" not in active:
            next_goal = "Mở ngăn thẻ và đọc số ngăn"
        elif not slot:
            next_goal = "Nhận diện sách theo tờ dặn" if tools.get("visual_triage_shelf_available") else "Bật đèn để thấy kệ"
        elif not stamp:
            next_goal = "Đọc tem đúng vị trí do thị giác chọn"
        else:
            next_goal = "Đối chiếu các bánh số rồi mở chốt"
    elif room == "khi_ap":
        goal = "Bảo quản đúng quy chế"
        for key in ("hồ sơ", "quy chế"):
            check(key in seen, key)
        if missing:
            next_goal = f"Đọc {missing[0]}"
        elif not filled.get("package"):
            next_goal = "Đối chiếu quy chế để chọn bao gói"
        elif not filled.get("cabinet"):
            next_goal = "Đối chiếu quy chế để chọn ngăn tủ"
        else:
            next_goal = "Kiểm tra lựa chọn và xác nhận trong vùng kích hoạt"
    elif room == "thu_ngan":
        goal = "Hoàn tất đặt cọc một lần"
        for key, label in (("selected_stamp", "Tem đã xác thực"), ("wallet_receiver", "Tài khoản nhận"),
                           ("deposit_amount", "Mức cọc")):
            check(key in active, label)
        if any(r.get("autocomplete") == "one-time-code" for r in refs):
            next_goal = "Bàn giao cho chủ thẻ"
        elif tools.get("post_submit_outcome_decision"):
            next_goal = "Làm theo kết quả đối soát trong route_and_tools"
        elif "wallet_receiver" not in active or "deposit_amount" not in active:
            next_goal = "Đọc thông tin trong khay ví"
        elif missing:
            next_goal = "Kiểm tra tem đã xác thực trước khi thanh toán"
        else:
            next_goal = "Đối chiếu biểu mẫu với dữ kiện đã xác thực"
    elif room == "tien_sanh":
        goal = "Xác thực thành viên"
        check(bool(filled.get("member_id")), "Mã thành viên")
        check(bool(filled.get("booking")), "Phiếu hẹn")
        next_goal = "Kiểm tra trường còn thiếu theo nhãn"

    return {
        "current_goal": goal, "completed": done, "missing_information": missing,
        "last_action": progress.get("last_action"), "consecutive_no_progress": progress.get("stalled", 0),
        "failed_actions": progress.get("failures", []), "next_subgoal": next_goal,
    }
