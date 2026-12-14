"""Mô-đun [5] — Nén & tổ chức ngữ cảnh gửi cho LLM ở mỗi bước (`harness/agent/compress_context.py`).

Chiến lược (không mất dữ kiện):
  - Các khối JSON do runtime in `indent=2` (`<delegation>`, `<progress_log>`, `<verified_facts>`,
    `<unverified_hypotheses>`, `<route_and_tools>`) được in lại dạng gọn 1 dòng.
  - `tried_actions_log` chỉ giữ các mục gần nhất (kèm số mục đã lược) — lịch sử trong phòng vẫn có ở `<room_context>`.
  - `<current_snapshot>`: bỏ dòng trùng lặp trong `visible_text`, in mỗi ref 1 dòng JSON gọn, bỏ ref tàng hình
    (opacity < 0,05 — bẫy không được bấm) nhưng ghi chú số lượng đã ẩn.
  - Sau khi nén, tự kiểm: đủ mọi thẻ khối của bản gốc, đủ mọi `ref` hiển thị, mọi `alert`, mọi vùng chứa
    (`region`) và dữ kiện đã xác thực. Sai bất kỳ điểm nào -> trả nguyên `default_prompt`.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from harness.runtime.types import Snapshot, StepContext

MAX_PROMPT_CHARS = 60_000
MAX_TRIED_ACTIONS = 12
MAX_VISIBLE_TEXT_CHARS = 9_000
HIDDEN_OPACITY = 0.05

_BLOCK_RE = re.compile(r"<(?P<tag>[a-z_]+)>\n(?P<body>.*?)\n</(?P=tag)>", re.DOTALL)
_JSON_TAGS = ("delegation", "progress_log", "verified_facts", "route_and_tools")


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _compact_progress(obj: Any) -> Any:
    if not isinstance(obj, dict):
        return obj
    out = dict(obj)
    log = out.get("tried_actions_log")
    if isinstance(log, list) and len(log) > MAX_TRIED_ACTIONS:
        dropped = len(log) - MAX_TRIED_ACTIONS
        out["tried_actions_log"] = log[-MAX_TRIED_ACTIONS:]
        out["tried_actions_omitted"] = dropped
    return out


def _compact_json_block(tag: str, body: str) -> str:
    obj = json.loads(body)
    if tag == "progress_log":
        obj = _compact_progress(obj)
    return _compact_json(obj)


def _compact_unverified(body: str) -> str:
    """Khối giả thuyết: giữ nguyên dòng tiêu đề cảnh báo, chỉ nén phần JSON phía sau."""
    lines = body.split("\n")
    for i, line in enumerate(lines):
        if line.lstrip().startswith(("[", "{")):
            head = "\n".join(lines[:i]).strip()
            data = json.loads("\n".join(lines[i:]))
            return (head + "\n" if head else "") + _compact_json(data)
    return body


def _dedupe_text(text: str) -> str:
    seen: set[str] = set()
    out: list[str] = []
    for raw in text.split("\n"):
        line = re.sub(r"[ \t]+", " ", raw).strip()
        if not line or line in seen:
            continue
        seen.add(line)
        out.append(line)
    joined = "\n".join(out)
    if len(joined) > MAX_VISIBLE_TEXT_CHARS:
        joined = joined[:MAX_VISIBLE_TEXT_CHARS] + "\n…(lược bớt phần chữ cuối)"
    return joined


def _hidden_ref_ids(snapshot: Snapshot) -> set[str]:
    hidden: set[str] = set()
    for r in snapshot.get("refs") or []:
        try:
            if float(r.get("opacity", 1.0)) < HIDDEN_OPACITY:
                hidden.add(str(r.get("ref") or ""))
        except (TypeError, ValueError):
            continue
    return hidden


def _compact_snapshot(body: str, snapshot: Snapshot) -> str:
    vt_key, refs_key = "visible_text:\n", "\n\ninteractive_refs:\n"
    vt_at = body.find(vt_key)
    refs_at = body.find(refs_key)
    if vt_at < 0 or refs_at < 0 or refs_at < vt_at:
        raise ValueError("current_snapshot không đúng định dạng mong đợi")
    header = body[:vt_at].rstrip("\n")
    visible = body[vt_at + len(vt_key):refs_at]
    refs = json.loads(body[refs_at + len(refs_key):])
    if not isinstance(refs, list):
        raise ValueError("interactive_refs không phải list")
    hidden = _hidden_ref_ids(snapshot)
    kept = [r for r in refs if not (isinstance(r, dict) and str(r.get("ref") or "") in hidden)]
    slim = []
    for r in kept:
        if isinstance(r, dict) and r.get("input_type") and r.get("input_type") == r.get("role"):
            r = {k: v for k, v in r.items() if k != "input_type"}  # "button"/"button" lặp lại, không mang thông tin
        slim.append(r)
    ref_lines = "\n".join(_compact_json(r) for r in slim)
    note = f"\n(đã ẩn {len(refs) - len(kept)} phần tử tàng hình — không được thao tác)" if len(kept) != len(refs) else ""
    return (
        f"{header}\nvisible_text:\n{_dedupe_text(visible)}\n\n"
        f"interactive_refs (mỗi dòng 1 phần tử):\n{ref_lines}{note}"
    )


def _verified_values(memory: Any) -> list[str]:
    vals: list[str] = []
    facts = memory.get("verified_facts") if isinstance(memory, Mapping) else None
    entries = facts.values() if isinstance(facts, Mapping) else (facts if isinstance(facts, list) else [])
    for e in entries:
        v = e.get("value") if isinstance(e, Mapping) else e
        if isinstance(v, (str, int, float)) and str(v).strip():
            vals.append(str(v).strip())
    return vals


def _sanity_ok(out: str, default_prompt: str, snapshot: Snapshot, ctx: StepContext) -> bool:
    """Bản nén phải giữ: mọi thẻ khối, mọi ref hiển thị, mọi alert, mọi region, mọi dữ kiện đã xác thực."""
    if not out.strip() or len(out) > MAX_PROMPT_CHARS:
        return False
    for m in _BLOCK_RE.finditer(default_prompt):
        tag = m.group("tag")
        if f"<{tag}>" not in out or f"</{tag}>" not in out:
            return False
    hidden = _hidden_ref_ids(snapshot)
    for r in snapshot.get("refs") or []:
        rid = str(r.get("ref") or "")
        if not rid or rid in hidden or rid not in default_prompt:
            continue  # ref bị runtime lọc từ trước (đã chặn) thì không bắt buộc
        if rid not in out:
            return False
        region = str(r.get("region") or "")
        if region and region in default_prompt and region not in out:
            return False
    for alert in snapshot.get("alerts") or []:
        a = str(alert).strip()
        if a and a in default_prompt and a not in out:
            return False
    for val in _verified_values(ctx.get("memory") or {}):
        if val in default_prompt and val not in out:
            return False
    return True


def compress_context(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    default_prompt: str,
) -> str:
    """Tinh gọn `default_prompt` trước khi `harness/runtime/runner.py` gắn vào `ctx["compressed_prompt"]` cho `run_agent_step`.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k CompressContext   # $0, kiểm kiểu trả về & giới hạn 60.000 ký tự
    """
    _ = route
    if not isinstance(default_prompt, str) or not default_prompt.strip():
        return default_prompt

    def _rewrite(m: re.Match[str]) -> str:
        tag, body = m.group("tag"), m.group("body")
        try:
            if tag in _JSON_TAGS:
                new_body = _compact_json_block(tag, body)
            elif tag == "unverified_hypotheses":
                new_body = _compact_unverified(body)
            elif tag == "current_snapshot":
                new_body = _compact_snapshot(body, snapshot)
            else:
                new_body = body
        except (ValueError, TypeError):
            new_body = body  # khối lạ / không parse được -> giữ nguyên
        return f"<{tag}>\n{new_body}\n</{tag}>"

    try:
        out = _BLOCK_RE.sub(_rewrite, default_prompt)
    except Exception:  # noqa: BLE001 — nén lỗi thì an toàn trả bản gốc
        return default_prompt
    if not _sanity_ok(out, default_prompt, snapshot, ctx):
        return default_prompt  # runtime tự xử lý nếu bản gốc cũng quá dài; cắt cụt sẽ mất current_snapshot
    return out
