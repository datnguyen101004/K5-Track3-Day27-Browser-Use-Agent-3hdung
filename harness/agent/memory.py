"""Ghi nhận bằng chứng quan sát được và theo dõi hạn dùng của dữ liệu biểu mẫu."""
from __future__ import annotations

import re
from typing import Any, Mapping
from unicodedata import normalize

from harness.agent.task_state import track_progress
from harness.runtime.memory_schema import ensure_memory_structure, normalize_dom_text
from harness.runtime.types import Snapshot

_STAMP = r"(?<![\w-])LC-\d+(?![\w-])"
_CARRIED_STAMP = re.compile(rf"^\s*(?:🔖\s*)?(?:Thẻ kho xác nhận\s*[—–:-]\s*)?Ấn bản đang cầm\s*:\s*({_STAMP})", re.I | re.M)
_BOOK_STAMP = re.compile(rf"^\s*(?:Gáy sách in mã tem|Tem lưu chiểu in trên gáy)[^\n]*?(?:\s*\n\s*)?({_STAMP})", re.I | re.M)
_LOCK = r"kh(?:óa|oá|oa)"
_OPEN_LOCK = re.compile(rf"^(?:trạng thái\s+)?(?:hộp|ổ)\s+{_LOCK}(?:\s+đồng)?\s*[:—–-]?\s*đã\s+mở\b")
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
) -> None:
    entry = {
        "key": key,
        "value": value,
        "status": "verified_active" if verified else "unverified",
        "evidence": {"channel": channel, "exact_text": exact_text.strip(), "step": step},
    }
    if verified:
        entry["durability"] = "durable"
    _store(container, key, entry)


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
    name = normalize_dom_text(label.split("|", 1)[0])
    evidence = candidate.get("evidence") or {}
    return (
        role == "button"
        and last.get("action_type") == "click_ref"
        and last.get("gate_verdict") == "ALLOW"
        and last.get("ok") is True
        and last.get("step", -1) >= evidence.get("step", 0)
        and bool(re.match(rf"^mở (?:chốt|{_LOCK})\b", name))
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
    announced = next(
        (line for line in [*snapshot.get("statuses", []), *text.splitlines()]
         if _OPEN_LOCK.match(normalize_dom_text(line))),
        "",
    )
    carried = _CARRIED_STAMP.search(text)
    seen = _BOOK_STAMP.search(text)
    confirmed = re.search(_STAMP, announced, re.I)
    if announced and carried and (not confirmed or carried[1].casefold() == confirmed[0].casefold()):
        _record(memory["verified_facts"], "selected_stamp", carried[1].upper(), carried[0], step)
    elif confirmed:
        channel = "dom_text" if normalize_dom_text(announced) in normalize_dom_text(text) else "aria_status"
        _record(memory["verified_facts"], "selected_stamp", confirmed[0].upper(), announced, step, channel=channel)
    elif candidate.get("value") and _confirmed_transition(memory, events, candidate):
        _record(
            memory["verified_facts"], "selected_stamp", candidate["value"],
            candidate["evidence"]["exact_text"], step, channel="confirmed_room_transition",
        )
    else:
        if seen:
            _record(hypotheses, "selected_stamp", seen[1].upper(), seen[0], step, verified=False)
        return
    _discard(hypotheses, "selected_stamp")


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
    _invalidate_form(snapshot, memory, events)
    track_progress(snapshot, memory, ctx or {})
    return memory
