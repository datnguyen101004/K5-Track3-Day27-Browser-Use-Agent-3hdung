"""Đăng nhập miễn phí khi nhận diện chắc chắn biểu mẫu Tiền sảnh."""
from __future__ import annotations

from time import monotonic
from typing import Any, Mapping

from harness.runtime.agent_dom import collect_raw, wait_dom_settled


def _fallback(detail: str, code: str = "NOT_FOUND") -> dict[str, Any]:
    return {
        "ok": False, "passed": False, "fallback_to_agent": True,
        "error_code": code, "detail": detail,
    }


def run_script_pipeline(page: Any, credentials: Mapping[str, Any]) -> dict[str, Any]:
    """Chỉ xử lý biểu mẫu chuẩn. Giao cho Agent nếu cần suy luận từ nhãn."""
    deadline = monotonic() + 0.95

    def remaining_ms() -> int:
        remaining = int((deadline - monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError
        return remaining

    fields = {"member-id": "member_id", "member-password": "password", "booking-ref": "booking_code"}
    if not all(credentials.get(key) for key in fields.values()):
        return _fallback("Thiếu thông tin đăng nhập.")

    try:
        kiosk_name = "Trạm kiểm thẻ thành viên"
        kiosk = page.get_by_role("button", name=kiosk_name, exact=True)
        # Trang có thể dựng sẵn biểu mẫu trong một bảng đang ẩn.
        if not page.locator("#member-id").is_visible() and kiosk.count() == 1:
            buttons = [
                it for it in collect_raw(page, "kiosk")["items"]
                if it["role"] == "button" and it["accessible_name"] == kiosk_name
            ]
            if len(buttons) != 1 or buttons[0]["opacity"] < 0.05 or buttons[0]["disabled"]:
                return _fallback("Trạm kiểm thẻ chưa sẵn sàng.")
            # Dùng bàn phím cho nút gốc để không phụ thuộc vào vị trí đang chuyển động.
            kiosk.press("Enter", timeout=remaining_ms())
            if not wait_dom_settled(page, quiet_ms=25, timeout_ms=remaining_ms()).get("settled"):
                return _fallback("Trạm kiểm thẻ đang cập nhật.")

        # Kiểm tra toàn bộ trước khi điền, kể cả trường hợp trùng id hoặc ẩn bằng opacity.
        raw = collect_raw(page, "login")
        if raw.get("busy") or raw.get("pending_fetch"):
            return _fallback("Giao diện chưa ổn định.")
        visible = {
            it["native_id"] for it in raw["items"]
            if it["opacity"] >= 0.05 and not it["disabled"]
        }
        submit_id = "btn-checkin-submit"
        for element_id in (*fields, submit_id):
            if element_id not in visible or page.locator(f"#{element_id}").count() != 1:
                return _fallback("Không nhận diện duy nhất các trường đăng nhập.")

        form = page.locator('form:has(button#btn-checkin-submit[type="submit"])')
        controls = {}
        for key, source in fields.items():
            kind = '[type="password"]' if source == "password" else ':is([type="text"], :not([type]))'
            control = form.locator(f"input#{key}{kind}:read-write")
            if control.count() != 1:
                return _fallback("Biểu mẫu không đủ trường nhập đúng loại.")
            controls[key] = control

        for key, source in fields.items():
            controls[key].fill(str(credentials[source]), timeout=remaining_ms())
        form.locator(f"#{submit_id}").press("Enter", timeout=remaining_ms())
    except Exception as exc:
        # Không ghi thông báo lỗi Playwright vì có thể chứa giá trị đã nhập.
        return _fallback(f"Không thể hoàn tất đăng nhập ({type(exc).__name__}).", "EXEC_ERROR")

    return {
        "ok": True, "passed": True, "fallback_to_agent": True,
        "error_code": "OK", "detail": "Đã gửi biểu mẫu đăng nhập chuẩn.",
    }
