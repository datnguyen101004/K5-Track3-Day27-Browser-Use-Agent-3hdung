"""Thao tác theo nhãn và dữ kiện đã biết. Giao lựa chọn cần suy luận cho model."""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.runtime.types import StepContext

Ref = dict[str, Any]


def _one(refs: list[Ref], pattern: str, role: str = "button") -> Ref | None:
    matches = [r for r in refs if r.get("role") == role and re.search(pattern, r.get("name", ""), re.I)]
    return matches[0] if len(matches) == 1 else None


def _act(ref: Ref | None, kind: str = "click_ref", **extra: str) -> dict[str, Any] | None:
    if not ref:
        return None
    return {"type": kind, "ref": ref["ref"], "role": ref["role"], "name": ref["name"],
            "region": ref.get("region", ""), "reason": "Thao tác theo nhãn và trạng thái hiện tại.", **extra}


def _login(refs: list[Ref], ctx: StepContext) -> dict[str, Any] | None:
    trusted = ctx.get("trusted") or {}
    filled = ctx.get("form_values") or {}
    passwords = [r for r in refs if r.get("input_type") == "password"]
    if len(passwords) != 1:
        return None
    pw = passwords[0]
    form = [r for r in refs if r.get("region") == pw.get("region") and r is not pw]
    for field, key, label in (("member_id", "member_id", r"thẻ|thành viên"), ("booking", "booking_code", r"phiếu hẹn")):
        if not trusted.get(key):
            return None
        if not filled.get(field):
            return _act(_one(form, label, "textbox"), "fill_ref", field=field, value=str(trusted[key]))
    log = (ctx.get("memory") or {}).get("tried_actions_log") or []
    if log and log[-1].get("ok") and log[-1].get("fingerprint") == pw.get("fingerprint") and pw.get("fingerprint"):
        return _act(_one(form, r"^(?:xác thực|đăng nhập|kiểm thẻ)\b"))
    return _act(pw, "fill_ref", field="password", value="{{VAULT_PASSWORD}}")


def _cashier(refs: list[Ref], ctx: StepContext, close: Ref | None) -> dict[str, Any] | None:
    decision = ctx.get("last_submit_decision")
    if decision == "PROCEED_TO_OTP" and ctx.get("ledger_checked"):
        return _act(_one(refs, r"biên lai.*(?:nhập|tiếp tục)"))
    if decision == "RETRY_SUBMIT_ONCE" and ctx.get("ledger_checked"):
        return _act(_one(refs, r"thử thanh toán lại|thử lại"))
    if ctx.get("submit_count") and decision != "FIX_FORM_AND_RESUBMIT":
        return None

    facts = (ctx.get("memory") or {}).get("verified_facts") or {}
    entries = facts.values() if isinstance(facts, Mapping) else facts
    values = {e.get("key"): str(e["value"]) for e in entries if isinstance(e, Mapping)
              and e.get("status") == "verified_active" and e.get("value")}
    if not {"wallet_receiver", "deposit_amount"} <= values.keys():
        return _act(_one(refs, r"^khay ví\b")) if not close else None
    if not values.get("selected_stamp"):
        return None
    pay = _one(refs, r"^thanh toán cọc\b")
    if not pay:
        return _act(close or _one(refs, r"^máy thu ngân\b"))
    form = [r for r in refs if r.get("region") == pay.get("region")]
    filled = ctx.get("form_values") or {}
    for field, label, value in (
        ("artifact_stamp", r"mã tem", values["selected_stamp"]),
        ("receiver", r"tài khoản nhận", values["wallet_receiver"]),
        ("amount", r"số tiền|mức cọc", re.sub(r"\D", "", values["deposit_amount"])),
    ):
        if filled.get(field) != value:
            if field == "artifact_stamp":
                return _act(_one(form, label, "combobox"), "select_ref", value=value, field=field)
            return _act(_one(form, label, "textbox"), "fill_ref", value=value, field=field)
    wallet = _one(form, r"nguồn ví", "combobox")
    if wallet and not filled.get("wallet_source"):
        options = wallet.get("options") or []
        if len(options) != 1:
            return None
        return _act(wallet, "select_ref", field="wallet_source", value=options[0])
    pledge = _one(form, r"cam kết.*hoàn trả", "checkbox")
    if pledge and not pledge.get("checked"):
        return _act(pledge, "check_ref", field="return_pledge")
    return _act(pay, field="pay")


def routine_action(refs: list[Ref], route: Mapping[str, Any], ctx: StepContext,
                   vision_available: bool) -> dict[str, Any] | None:
    memory = ctx.get("memory") or {}
    progress = memory.get("_task_progress") or {}
    if progress.get("failed") or progress.get("stalled"):
        return None
    dialogs = [r for r in refs if r.get("in_dialog")]
    if dialogs:
        return _act(_one(dialogs, r"^đóng thông báo\b"))
    close = _one(refs, r"^cất lại\b")
    seen = progress.get("seen", [])
    room = route.get("context_id")
    if room == "tien_sanh":
        return _login(refs, ctx)
    if room == "muc_luc":
        if "tờ dặn" not in seen:
            return _act(close or _one(refs, r"^tờ dặn\b"))
        facts = memory.get("verified_facts") or {}
        drawer = facts.get("drawer_digit") if isinstance(facts, Mapping) else None
        if not isinstance(drawer, Mapping) or drawer.get("status") != "verified_active":
            return _act(_one(refs, r"^(?:kéo|mở) ngăn thẻ\b") or close or _one(refs, r"^ngăn thẻ\b"))
        if vision_available:
            # Runtime đã lưu yêu cầu nguyên văn khi quan sát tờ dặn.
            return _act(close) if close else {"type": "visual_triage_shelf", "reason": "Nhận diện theo tờ dặn."}
    if room == "khi_ap":
        if any(r.get("role") == "combobox" for r in refs):
            return None
        if close:
            return _act(close)
        for key in ("hồ sơ", "quy chế"):
            if key not in seen:
                return _act(_one(refs, key))
        return _act(_one(refs, r"trạm điều khiển"))
    if room == "thu_ngan":
        return _cashier(refs, ctx, close)
    return None
