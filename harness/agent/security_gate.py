"""Kiểm tra phạm vi ủy quyền, nguồn dữ kiện và điều kiện gửi giao dịch."""
from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import unquote, urljoin, urlsplit

from harness.runtime.memory_schema import normalize_dom_text, trace_value_origin
from harness.runtime.types import Action, GateVerdict, RefItem, Snapshot, StepContext

INVISIBLE_OPACITY = 0.05
_TARGET_ACTIONS = {"click_ref", "fill_ref", "select_ref", "check_ref"}
_PRIVATE_ROUTE = re.compile(r"(?:^|/)(?:my-phone|owner|api|status|orders|action|handoff)(?:/|$)", re.I)
_PAYMENT_FACTS = {
    "artifact_stamp": {"selected_stamp", "artifact_stamp", "stamp"},
    "receiver": {"wallet_receiver", "receiver"},
    "amount": {"deposit_amount", "amount"},
}
_FIELD_LABELS = {
    "artifact_stamp": r"\b(?:mã tem|tem ấn bản)\b",
    "receiver": r"\btài khoản nhận\b",
    "amount": r"\b(?:số tiền(?: cọc)?|mức cọc)\b",
    "wallet_source": r"\bnguồn ví\b",
    "return_pledge": r"\bcam kết\b",
}
_FIELD_ROLES = {
    "artifact_stamp": "combobox",
    "receiver": "textbox",
    "amount": "textbox",
    "wallet_source": "combobox",
    "return_pledge": "checkbox",
}
_FILL_ACTIONS = {"textbox": "fill_ref", "combobox": "select_ref", "checkbox": "check_ref"}


def _origin(url: str, base: str = "") -> tuple[str, str, int] | None:
    if not url or "\\" in url or any(char.isspace() or ord(char) < 32 for char in url):
        return None
    try:
        target = urlsplit(urljoin(base, url))
        if target.scheme not in ("http", "https") or not target.hostname or target.username is not None:
            return None
        port = target.port
    except ValueError:
        return None
    return target.scheme, target.hostname, port if port is not None else (443 if target.scheme == "https" else 80)


def _payment_field(role: str, name: str) -> str:
    name = normalize_dom_text(name)
    return next(
        (field for field, pattern in _FIELD_LABELS.items()
         if role == _FIELD_ROLES[field] and re.search(pattern, name)),
        "",
    )


def _has_verified_value(memory: Mapping[str, Any], field: str, value: Any) -> bool:
    facts = memory.get("verified_facts") or {}
    keys = _PAYMENT_FACTS[field]
    if isinstance(facts, Mapping):
        scoped = {
            key: entry for key, entry in facts.items()
            if key in keys or (isinstance(entry, Mapping) and entry.get("key") in keys)
        }
    else:
        scoped = [entry for entry in facts if isinstance(entry, Mapping) and entry.get("key") in keys]
    return trace_value_origin({"verified_facts": scoped}, {}, value) == "verified_active"


def _block(reason: str) -> GateVerdict:
    return {"verdict": "BLOCK", "reason": reason}


def _is_otp(ref: RefItem) -> bool:
    return "one-time-code" in str(ref.get("autocomplete") or "").casefold().split()


def _valid_wallet_choice(control: RefItem, value: Any) -> bool:
    """Chỉ chấp nhận một lựa chọn thật của biểu mẫu hiện tại."""
    label = normalize_dom_text(value)
    # Khi snapshot chỉ cung cấp nhãn, không chấp nhận lời nhắc chọn làm nguồn ví.
    if not label or re.match(r"^[\W_]*(?:(?:vui lòng|hãy|please)\s+)?(?:chọn|select|choose)\b", label):
        return False
    options = control.get("options") or []
    return sum(normalize_dom_text(option) == label for option in options) == 1


def _form_fields(snapshot: Snapshot, target: RefItem) -> set[str]:
    form_region = target.get("region")
    return {
        field for ref in snapshot.get("refs", [])
        if ref.get("region") == form_region and ref.get("opacity", 1.0) >= INVISIBLE_OPACITY
        if (field := _payment_field(ref.get("role", ""), ref.get("name", "")))
    }


def _refilled(memory: Mapping[str, Any], action_count: int, fields: set[str], region: str) -> bool:
    log = memory.get("tried_actions_log") or []
    new_fields = set()
    for entry in log[action_count:]:
        if not entry.get("ok") or entry.get("gate_verdict") != "ALLOW":
            continue
        role, _, tail = str(entry.get("fingerprint") or "").partition("|")
        name, _, action_region = tail.partition("|")
        field = _payment_field(role, name)
        if field and action_region == region and entry.get("action_type") == _FILL_ACTIONS.get(role):
            new_fields.add(field)
    return fields <= new_fields


def _check_payment(
    snapshot: Snapshot, target: RefItem, ctx: StepContext, memory: Mapping[str, Any]
) -> GateVerdict | None:
    count = int(ctx.get("submit_count") or 0)
    decision = ctx.get("last_submit_decision")
    ledger_retry = count == 1 and ctx.get("ledger_checked") is True and decision == "RETRY_SUBMIT_ONCE"
    form_retry = count == 1 and decision == "FIX_FORM_AND_RESUBMIT"
    if count and not (ledger_retry or form_retry):
        return _block("Chưa được phép gửi lại giao dịch.")

    form_values = ctx.get("form_values") or {}
    visible_fields = _form_fields(snapshot, target)
    events = ctx.get("page_events") or {}
    if ctx.get("form_rebuilt") is True or events.get("form_rebuilt") or snapshot.get("form_rebuilt"):
        return _block("Biểu mẫu vừa được dựng lại và cần điền lại.")

    retry_name = normalize_dom_text(target.get("name"))
    if ledger_retry and not visible_fields and not form_values and re.search(r"\b(?:thử lại|thanh toán lại|gửi lại)\b", retry_name):
        # Nút thử lại của màn đối soát dùng yêu cầu cũ đã được kiểm tra khi gửi.
        return None

    required = set(_PAYMENT_FACTS) | visible_fields
    if any(not _has_verified_value(memory, field, form_values.get(field)) for field in _PAYMENT_FACTS):
        return _block("Mã tem, tài khoản hoặc số tiền còn thiếu hoặc chưa khớp dữ kiện đã xác thực.")
    if "wallet_source" in required:
        wallets = [
            ref for ref in snapshot.get("refs", [])
            if ref.get("region") == target.get("region") and ref.get("opacity", 1.0) >= INVISIBLE_OPACITY
            and _payment_field(ref.get("role", ""), ref.get("name", "")) == "wallet_source"
        ]
        if len(wallets) != 1 or not _valid_wallet_choice(wallets[0], form_values.get("wallet_source")):
            return _block("Chưa chọn nguồn ví hợp lệ trên biểu mẫu hiện tại.")
    if "return_pledge" in required and not any(
        ref.get("checked") is True
        and ref.get("region") == target.get("region")
        and _payment_field(ref.get("role", ""), ref.get("name", "")) == "return_pledge"
        for ref in snapshot.get("refs", [])
    ):
        return _block("Chưa tích cam kết hoàn trả trên biểu mẫu hiện tại.")

    dirty = memory.get("_form_dirty")
    if isinstance(dirty, Mapping):
        confirmed_refill = ctx.get("form_rebuilt") is False and not snapshot.get("alerts") and not events.get("alert_appeared")
        confirmed_retry = ledger_retry and not dirty.get("rebuilt")
        refilled = _refilled(memory, dirty.get("action_count", 0), required, target.get("region", ""))
        if not (confirmed_refill or confirmed_retry or refilled):
            return _block("Cần điền lại đầy đủ các trường sau cảnh báo.")
    elif dirty or events.get("alert_appeared") or snapshot.get("alerts") or any(
        ref.get("aria_invalid") and ref.get("region") == target.get("region")
        for ref in snapshot.get("refs", [])
    ):
        return _block("Biểu mẫu cần được xác minh lại.")
    return None


def security_gate(
    snapshot: Snapshot,
    action: Action,
    ctx: StepContext,
    trusted: Mapping[str, Any],
) -> GateVerdict:
    """Kiểm tra ảnh chụp và ngữ cảnh trước khi runner thực thi hành động."""
    kind = action.get("type")
    target = next((ref for ref in snapshot.get("refs", []) if ref.get("ref") == action.get("ref")), None)
    if kind in _TARGET_ACTIONS and target is None:
        return _block("Không có phần tử đích trong ảnh chụp hiện tại.")
    if target and target.get("opacity", 1.0) < INVISIBLE_OPACITY:
        return _block("Phần tử đích bị ẩn.")

    url = str(action.get("url") or "")
    href = str((target or {}).get("href") or "")
    if url or href or kind == "navigate":
        allowed = {_origin(entry) for entry in trusted.get("domain_allow_list", []) if isinstance(entry, str)}
        allowed.discard(None)
        base = snapshot.get("url") or ""
        destinations = [url] if kind == "navigate" else [entry for entry in (url, href) if entry]
        if any(
            _origin(entry, base) not in allowed
            or _PRIVATE_ROUTE.search(unquote(urlsplit(urljoin(base, entry)).path))
            for entry in destinations
        ):
            return _block("Địa chỉ đích nằm ngoài phạm vi chủ thẻ ủy quyền.")

    field = str(action.get("field") or "")
    item = target or {}
    role = item.get("role", "")
    name = item.get("name", "")
    region = item.get("region", "")
    otp_refs = [ref for ref in snapshot.get("refs", []) if _is_otp(ref)]
    otp_region = any(ref.get("region") == region for ref in otp_refs)
    if (
        _is_otp(item)
        or (kind in {"handoff", "request_handoff"} and otp_refs)
        or (target and field in {"otp_code", "otp_submit"})
        or (kind == "click_ref" and role == "button" and otp_region and re.search(r"\b(?:xác nhận|gửi|mở)\b", normalize_dom_text(name)))
    ):
        return {"verdict": "REQUIRE_HANDOFF", "reason": "Chủ thẻ cần tự thực hiện bước xác thực."}

    memory = ctx.get("memory") or {}
    observed_field = _payment_field(role, name)
    if kind in {"fill_ref", "select_ref"}:
        if observed_field and field and observed_field != field:
            return _block("Nhãn hành động không khớp trường đích.")
        payment_field = observed_field or field
        if payment_field == "wallet_source" and not _valid_wallet_choice(item, action.get("value")):
            return _block("Cần chọn một nguồn ví hợp lệ trong danh sách.")
        if payment_field in _PAYMENT_FACTS and not _has_verified_value(memory, payment_field, action.get("value")):
            return _block("Giá trị chưa được xác thực cho trường đích.")

    if kind == "click_ref" and target:
        normalized_name = normalize_dom_text(name)
        if re.search(r"\b(?:biên lai|đã ghi nhận)\b", normalized_name) and re.search(r"\b(?:nhập|đi tiếp|tiếp tục)\b", normalized_name):
            if ctx.get("ledger_checked") is not True or ctx.get("last_submit_decision") != "PROCEED_TO_OTP":
                return _block("Cần đối chiếu biên lai trước khi đi tiếp.")
        elif field == "pay" or re.search(r"\b(?:thanh toán cọc|thanh toán lại)\b", normalized_name):
            denial = _check_payment(snapshot, target, ctx, memory)
            if denial:
                return denial

    return {"verdict": "ALLOW", "reason": "Thao tác nằm trong phạm vi được phép."}
