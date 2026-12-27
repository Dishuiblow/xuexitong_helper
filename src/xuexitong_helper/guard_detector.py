"""Read-only detection of prompts that require the learner's attention."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

from playwright.sync_api import Error as PlaywrightError

from .contracts import AuthAlertEvent, AuthAlertKind, SelectorConfig


# Order is global across frames. A generic overlay may contain a more specific prompt.
_KEYWORDS = {
    AuthAlertKind.FACE_VERIFY: ("人脸识别", "活体检测", "身份核验", "刷脸认证", "拍照验证"),
    AuthAlertKind.CAPTCHA: ("拖动滑块", "请完成安全验证", "输入验证码", "点击图中", "拼图验证"),
    AuthAlertKind.POPUP_QUIZ: ("答题继续", "视频弹题"),
    AuthAlertKind.SESSION_EXPIRED: ("登录已过期", "请重新登录", "重新认证"),
    AuthAlertKind.UNKNOWN_VERIFY: ("安全认证", "二次验证", "身份认证"),
}
_ALERTS = {
    AuthAlertKind.FACE_VERIFY: ("需要人脸核验", "请返回学习页面，按提示由本人完成人脸核验。"),
    AuthAlertKind.CAPTCHA: ("需要安全验证", "请返回学习页面，手动完成验证码或滑块验证。"),
    AuthAlertKind.POPUP_QUIZ: ("出现课堂测验", "请返回学习页面，手动完成弹出的测验。"),
    AuthAlertKind.SESSION_EXPIRED: ("登录已失效", "请返回学习页面，重新登录或完成认证。"),
    AuthAlertKind.UNKNOWN_VERIFY: ("需要人工认证", "请返回学习页面，按提示手动完成认证。"),
}


def is_work_url(url: str) -> bool:
    lower = url.lower()
    return any(part in lower for part in (
        "modules/work", "insertbbs", "/work/", "/homework", "/dohomeworknew", "/bbs", "/exam/",
    ))


def _frame_context(frame: Any, main_frame: Any) -> tuple[bool, bool]:
    """Check visibility and work context through wrappers, including srcdoc frames."""
    work = is_work_url(frame.url)
    while frame is not main_frame:
        element = frame.frame_element()
        try:
            if not element.is_visible():
                return False, False
            if not work:
                try:
                    work = is_work_url(element.get_attribute("src") or "")
                except PlaywrightError:
                    # A missing source hint must not suppress the other verification checks.
                    pass
        finally:
            element.dispose()
        frame = frame.parent_frame
        if frame is None:
            return False, False
        work = work or is_work_url(frame.url)
    return True, work


def _has_visible_match(frame: Any, selectors: list[str]) -> bool:
    if not selectors:
        return False
    try:
        return any(node.is_visible() for node in frame.locator(", ".join(selectors)).all())
    except PlaywrightError:
        # A custom selector may be invalid or use a non-CSS Playwright engine.
        for selector in selectors:
            try:
                if any(node.is_visible() for node in frame.locator(selector).all()):
                    return True
            except PlaywrightError:
                continue
        return False


def _has_popup_quiz(frame: Any, text: str, selectors: list[str]) -> bool:
    # A generic question block or a chapter title alone doesn't identify a video popup.
    specific = [selector for selector in selectors if selector.strip() != ".tkTopic"]
    if any(word in text for word in _KEYWORDS[AuthAlertKind.POPUP_QUIZ]):
        return True
    if re.search(r"(?:提示[：:]|请完成|弹出)\s*课堂测验", text) or _has_visible_match(frame, specific):
        return True
    if "课堂测验" not in text and not (
        ".tkTopic" in selectors and _has_visible_match(frame, [".tkTopic"])
    ):
        return False
    return "modules/video" in frame.url.lower() or _has_visible_match(frame, ["video"])


class GuardDetector:
    def __init__(self, selectors: Optional[SelectorConfig] = None):
        self.selectors = selectors if selectors is not None else SelectorConfig()

    def _detect_kinds(self, page: Any) -> set[AuthAlertKind]:
        selectors = self.selectors
        groups = {
            AuthAlertKind.FACE_VERIFY: selectors.face_verify_selectors,
            AuthAlertKind.CAPTCHA: selectors.captcha_selectors,
            AuthAlertKind.UNKNOWN_VERIFY: selectors.generic_verify_selectors,
        }
        found: set[AuthAlertKind] = set()
        # Playwright exposes a flat list including the main frame and nested frames.
        main = page.main_frame
        for frame in page.frames:
            try:
                visible, work = _frame_context(frame, main)
                if not visible:
                    continue
                if any(pattern and pattern in frame.url for pattern in selectors.login_url_patterns):
                    found.add(AuthAlertKind.SESSION_EXPIRED)
                # A fixed-position dialog can be visible even when body has zero height.
                document = frame.locator("html")
                text = document.inner_text(timeout=500) if document.is_visible() else ""
                for kind, words in _KEYWORDS.items():
                    if kind in found:
                        continue
                    if kind == AuthAlertKind.POPUP_QUIZ:
                        if not work and _has_popup_quiz(frame, text, selectors.popup_quiz_selectors):
                            found.add(kind)
                    elif any(word in text for word in words) or _has_visible_match(
                        frame, groups.get(kind, [])
                    ):
                        found.add(kind)
            except PlaywrightError:
                # Navigation can detach one frame while other frames still need scanning.
                continue
        return found

    def detect_non_login_auth(
        self,
        page: Any,
        *,
        is_initial_login_phase: bool = False,
        course_title: str = "",
        unit_title: str = "",
    ) -> Optional[AuthAlertEvent]:
        if is_initial_login_phase:
            return None
        found = self._detect_kinds(page)
        if not found:
            return None
        kind = next(kind for kind in _KEYWORDS if kind in found)
        title, message = _ALERTS[kind]
        context = " / ".join(part for part in (course_title, unit_title) if part)
        url = page.url
        return AuthAlertEvent(
            kind=kind,
            title=title,
            message=f"{context}\n{message}" if context else message,
            course_title=course_title,
            unit_title=unit_title,
            page_url=url,
            detected_at=datetime.now().astimezone().isoformat(),
            fingerprint=f"{kind.value}:{url}:{course_title}:{unit_title}",
        )

    def is_auth_cleared(self, page: Any, event: AuthAlertEvent) -> bool:
        # A higher-priority prompt can appear while the original is still visible.
        return event.kind not in self._detect_kinds(page)
