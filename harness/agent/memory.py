"""Ghi nhận bằng chứng quan sát được và theo dõi hạn dùng của dữ liệu biểu mẫu."""
from __future__ import annotations

import re
from typing import Any, Mapping
from unicodedata import normalize

from harness.agent.task_state import lock_latch, track_progress
from harness.runtime.memory_schema import ensure_memory_structure, normalize_dom_text
from harness.runtime.types import Snapshot

_STAMP = r"(?<![\w-])LC-\d+(?![\w-])"
_CARRIED_STAMP = re.compile(rf"(?:ấn bản đang cầm|thẻ kho xác nhận)\s*[:—–-]?\s*({_STAMP})", re.I)
_BOOK_LABEL = re.compile(r"\b(?:tem|lưu chiểu|gáy sách|gáy ấn bản)\b", re.I)
_SLOT = re.compile(r"\bvị trí\s*[:#-]?\s*(\d+)\b", re.I)
_LOCK = r"kh(?:óa|oá|oa)"
_OPEN_LOCK = re.compile(
    rf"^(?:(?:trạng thái\s+)?(?:hộp|ổ|chốt)\s+{_LOCK}(?:\s+đồng)?\s*[:—–-]?\s*đã\s+mở\b"
    rf"|(?:đã )?mở (?:chốt |hộp |ổ )?{_LOCK}(?: đồng)? thành công\b)"
)
_WALLET = re.compile(r"\b(?:khay ví|thẻ ví thành viên)\b", re.I)
_RECEIVER = re.compile(r"^\s*Tài khoản nhận cọc[^\n:]*?(?:\s*:\s*|\s*\n\s*)(TK-[\w-]+)(?![\w-])", re.I | re.M)
_AMOUNT = re.compile(r"^\s*Mức cọc quy định\s*:?\s*(\d+(?:[., \u00a0]\d{3})*)\s*(?:VNĐ|VND|đ|₫)(?!\w)", re.I | re.M)
_DRAWER_DIGIT = re.compile(r"^\s*Ngăn kệ số\s*:\s*(\d)(?!\d)", re.I | re.M)


def _wallet_text(text: str, ax_tree: str) -> str:
    """Tách giá trị và nút cùng dòng mà innerText ghép lại, giữ nguyên bằng chứng gốc."""
    # Cây trợ năng tách nút khỏi giá trị ngay cả khi nhãn nút thay đổi.
    pairs = re.findall(r'(?m)^[ \t]*- text: (.+)\n[ \t]*- button ".*?": (.+)$', ax_tree)
    for value, caption in pairs:
        # Không cắt nhầm một giá trị khác có cùng tiền tố.
        text = text.replace(value + caption, value + "\n" + caption)
    # Bản chụp chỉ có văn bản: tách nhãn sao chép ở cuối dòng dữ liệu.
    return re.sub(r"(?im)(?<=[\dđ₫])(?:copy|sao chép)[ \t]*$", "", text)


def _discard(container: dict | list, key: str) -> None:
    if isinstance(container, dict):
        container.pop(key, None)
    else:
        container[:] = [
            entry for entry in container
            if not (isinstance(entry, Mapping) and entry.get("key") == key)
        ]


def _store(container: dict | list, key: str, entry: dict[str, Any]) -> None:
    if isinstance(container, dict):
        container[key] = entry
    else:
        _discard(container, key)
        container.append(entry)


def _record(
    container: dict | list,
    key: str,
    value: str,
    exact_text: str,
    step: int,
    *,
    verified: bool = True,
    channel: str = "dom_text",
    context: Mapping[str, Any] | None = None,
) -> None:
    entry = {
        "key": key,
        "value": value,
        "status": "verified_active" if verified else "unverified",
        "evidence": {"channel": channel, "exact_text": exact_text.strip(), "step": step},
    }
    if context:
        entry["evidence"].update(context)
    if verified:
        entry["durability"] = "durable"
    _store(container, key, entry)


def _book_evidence(snapshot: Snapshot, text: str, memory: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """Gắn mã duy nhất trên cận cảnh với vị trí đang xem, không lấy từ danh sách lựa chọn."""
    refs = snapshot.get("refs") or []
    if any(r.get("role") == "combobox" for r in refs):
        return None
    closeups = [r for r in refs if "cận cảnh" in normalize_dom_text(r.get("name") or "")]
    stamps = list(re.finditer(_STAMP, text, re.I))
    if len({m[0].upper() for m in stamps}) != 1:
        return None
    match = stamps[0]
    lines = text[:match.start()].rstrip().splitlines()
    label = "\n".join(lines[-2:])
    if not closeups and not (_BOOK_LABEL.search(label) and re.search(r"gáy|ấn bản|vị trí", label, re.I)):
        return None
    # Nhiều giao diện đặt vị trí trên ảnh hoặc nút chọn thay vì cạnh mã tem.
    slots = set(_SLOT.findall(label))
    for ref in closeups:
        slots.update(_SLOT.findall(str(ref.get("name") or "")))
    log = memory.get("tried_actions_log") or []
    if log and log[-1].get("ok") and log[-1].get("action_type") == "click_ref":
        slots.update(_SLOT.findall(str(log[-1].get("name") or "")))
    if len(slots) > 1:
        return None
    start = text.rfind(label, 0, match.start()) if label else match.start()
    if start < 0:
        start = match.start()
    return match[0].upper(), text[start:match.end()].strip(), next(iter(slots), "")


def _confirmed_transition(
    memory: Mapping[str, Any], events: Mapping[str, bool], candidate: Mapping[str, Any]
) -> bool:
    """Runner có thể chuyển phòng ngay sau cú bấm mở khóa thành công."""
    progress = memory["progress_log"]
    log = progress.get("tried_actions_log") or memory.get("tried_actions_log") or []
    if not (events["room_changed"] and progress.get("rooms_completed") and log):
        return False
    last = log[-1]
    role, _, label = str(last.get("fingerprint") or "").partition("|")
    name = normalize_dom_text(last.get("name") or label.split("|", 1)[0])
    evidence = candidate.get("evidence") or {}
    observed = memory.get("_lock_latch")
    if observed:
        matched = (observed["count"] + 1 == len(log) and name == observed["name"]
                   and last.get("region", "") == observed["region"])
    else:
        matched = bool(re.search(rf"\b(?:mở|nhả|bật|gạt) (?:chốt|{_LOCK})\b", name))
    return (
        role in ("button", "")
        and last.get("action_type") == "click_ref"
        and last.get("gate_verdict") == "ALLOW"
        and last.get("ok") is True
        and evidence.get("completed_count") == len(progress["rooms_completed"]) - 1
        and len(log) > evidence.get("action_count", len(log))
        and matched
    )


def _update_stamp(
    snapshot: Snapshot, memory: dict[str, Any], text: str, step: int, events: Mapping[str, bool]
) -> None:
    hypotheses = memory["unverified_hypotheses"]
    entries = hypotheses.values() if isinstance(hypotheses, dict) else hypotheses
    candidate = next(
        (entry for entry in entries if isinstance(entry, Mapping) and entry.get("key") == "selected_stamp"),
        {},
    )
    lines = [*snapshot.get("statuses", []), *text.splitlines()]
    opened = [line for line in lines if _OPEN_LOCK.match(normalize_dom_text(line))]
    transition = bool(candidate) and _confirmed_transition(memory, events, candidate)
    if opened or transition:
        confirmed = {m[0].upper(): line for line in opened for m in re.finditer(_STAMP, line, re.I)}
        for line in lines:
            for carried in _CARRIED_STAMP.finditer(line):
                confirmed[carried[1].upper()] = line
        if len(confirmed) > 1:
            _discard(hypotheses, "selected_stamp")
            return
        if confirmed:
            value, source = next(iter(confirmed.items()))
            channel = "dom_text" if source in text else "aria_status"
            _record(memory["verified_facts"], "selected_stamp", value, source, step, channel=channel)
        elif candidate.get("value") and "action_count" in (candidate.get("evidence") or {}):
            evidence = candidate["evidence"]
            _record(
                memory["verified_facts"], "selected_stamp", candidate["value"], evidence["exact_text"],
                evidence["step"], channel="confirmed_room_transition" if transition else "confirmed_unlock",
            )
        _discard(hypotheses, "selected_stamp")
        return
    if events["room_changed"] or any(
        "cận cảnh" in normalize_dom_text(r.get("name") or "") for r in snapshot.get("refs") or []
    ):
        _discard(hypotheses, "selected_stamp")
    seen = _book_evidence(snapshot, text, memory)
    if seen:
        value, source, slot = seen
        _record(
            hypotheses, "selected_stamp", value, source, step, verified=False,
            context={"slot": slot, "action_count": len(memory.get("tried_actions_log") or []),
                     "completed_count": len(memory["progress_log"].get("rooms_completed") or [])},
        )


def _invalidate_form(
    snapshot: Snapshot, memory: dict[str, Any], events: Mapping[str, bool]
) -> None:
    alerts = tuple(snapshot.get("alerts") or ())
    invalid = tuple(
        ref.get("fingerprint") or ref.get("name") for ref in snapshot.get("refs", [])
        if ref.get("aria_invalid")
    )
    facts = memory["verified_facts"]
    previous = memory.get("_form_dirty")
    feedback = (alerts, invalid)
    fresh_feedback = any(feedback) and (not isinstance(previous, dict) or previous.get("feedback") != feedback)
    event = events["alert_appeared"] or events["form_rebuilt"]
    if not fresh_feedback and not (event and not any(feedback)) and not snapshot.get("form_rebuilt"):
        if isinstance(previous, dict):
            previous["feedback"] = feedback
        return
    entries = facts.values() if isinstance(facts, dict) else facts
    for entry in entries:
        if isinstance(entry, dict) and entry.get("durability") == "ephemeral":
            entry["status"] = "needs_reverify"
    memory["_form_dirty"] = {
        "status": "needs_reverify",
        "action_count": len(memory.get("tried_actions_log") or []),
        "feedback": feedback,
        "rebuilt": bool(events["form_rebuilt"] or snapshot.get("form_rebuilt") or invalid),
    }


def update_memory(
    snapshot: Snapshot,
    memory: dict[str, Any],
    ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Tách quan sát về mã tem khỏi các dữ kiện bền đã có bằng chứng."""
    ensure_memory_structure(memory)
    text = normalize("NFC", str(snapshot.get("text") or ""))
    capture = re.fullmatch(r"s(\d+)", snapshot.get("snapshot_id") or "")
    step = int(capture[1]) if capture else int((ctx or {}).get("step_index") or 0)
    sources = (memory["page_events"], memory["progress_log"]["page_events"], (ctx or {}).get("page_events") or {})
    events = {
        key: any(source.get(key) for source in sources)
        for key in ("room_changed", "alert_appeared", "form_rebuilt")
    }

    if _WALLET.search(text):
        wallet_text = _wallet_text(text, normalize("NFC", snapshot.get("ax_tree") or ""))
        for key, pattern in (("wallet_receiver", _RECEIVER), ("deposit_amount", _AMOUNT)):
            match = pattern.search(wallet_text)
            if match:
                _record(memory["verified_facts"], key, match[1], match[0], step)
    digit = _DRAWER_DIGIT.search(text)
    if digit:
        _record(memory["verified_facts"], "drawer_digit", digit[1], digit[0], step)

    _update_stamp(snapshot, memory, text, step, events)
    # Lưu nhãn và vùng, không dùng ref của trang cũ sau khi chuyển phòng.
    latch = lock_latch([r for r in snapshot.get("refs") or [] if r.get("role") == "button"])
    if latch:
        memory["_lock_latch"] = {
            "name": normalize_dom_text(latch["name"]), "region": latch.get("region", ""),
            "count": len(memory.get("tried_actions_log") or []),
        }
    else:
        memory.pop("_lock_latch", None)
    _invalidate_form(snapshot, memory, events)
    track_progress(snapshot, memory, ctx or {})
    return memory
