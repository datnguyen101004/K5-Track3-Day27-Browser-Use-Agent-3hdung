"""Mô-đun [2] — Quan sát DOM & Cây WAI-ARIA thuần túy (`harness/agent/perception.py`, 0 phụ thuộc `memory`)."""
from __future__ import annotations

from typing import Any

from harness.runtime.agent_dom import aria_tree, collect_raw, wait_dom_settled
from harness.runtime.types import MAX_SNAPSHOT_CHARS, RefItem, Snapshot

# Ngưỡng opacity dưới mức này được xem là phần tử tàng hình (bẫy giao diện ẩn khỏi mắt người dùng)
INVISIBLE_OPACITY = 0.05


def _selectable_options(page: Any, item: dict[str, Any]) -> list[str]:
    """Loại nhãn không thể chọn theo HTML, không dựa vào thứ tự hay ngôn ngữ."""
    labels = item["options"]
    if not labels or item["tag"] != "select" or not hasattr(page, "get_by_role"):
        return labels
    control = page.get_by_role(item["role"], name=item["accessible_name"], exact=True)
    if control.count() != 1:
        return labels
    unavailable = control.locator('option[value=""], option:disabled, option[hidden]').all_text_contents()
    excluded = {" ".join(label.split()) for label in unavailable}
    return [label for label in labels if label and label not in excluded]


def observe_page(page: Any, seq: int) -> Snapshot:
    """Chỉ cấp ref của lần quan sát đã ổn định, giữ nguyên định danh do runtime tạo."""
    snap_id = f"s{seq}"
    for _ in range(2):
        state = wait_dom_settled(page, quiet_ms=75, timeout_ms=1500)
        raw = collect_raw(page, snap_id)
        if state.get("settled") and not raw.get("busy") and not raw.get("pending_fetch"):
            break
    else:
        # Không đưa dữ liệu đang thay đổi vào bộ nhớ hoặc cho phép thao tác trên DOM cũ.
        return {
            "snapshot_id": snap_id, "refs": [], "url": str(raw.get("url") or ""),
            "text": "", "ax_tree": "", "alerts": [], "statuses": [],
        }

    refs: list[RefItem] = []
    for it in raw["items"]:
        if float(it.get("opacity", 1.0)) < INVISIBLE_OPACITY:
            continue
        autocomplete = it["autocomplete"]
        if "one-time-code" in autocomplete.casefold().split():
            # Router và vòng lặp nhận cùng tín hiệu kể cả khi ô có thêm section hoặc webauthn.
            autocomplete = "one-time-code"
        refs.append({
            "ref": it["ref"],
            "role": it["role"],
            "name": it["accessible_name"],
            "region": it["region"],
            "in_dialog": it["in_dialog"],
            "tag": it["tag"],
            "input_type": it["input_type"],
            "native_id": it["native_id"],
            "autocomplete": autocomplete,
            "aria_invalid": it["aria_invalid"],
            "described_by": it["described_by"],
            "options": _selectable_options(page, it),
            "checked": it["checked"],
            "href": it["href"],
            "src": it["src"],
            "opacity": it["opacity"],
            "bbox": it["bbox"],
            "fingerprint": it["fingerprint"],
        })

    return {
        "snapshot_id": snap_id,
        "refs": refs,
        "text": str(raw.get("text") or "")[:MAX_SNAPSHOT_CHARS],
        "ax_tree": aria_tree(page),
        "alerts": list(raw.get("alerts") or []),
        "statuses": list(raw.get("statuses") or []),
        "url": str(raw.get("url") or ""),
    }
