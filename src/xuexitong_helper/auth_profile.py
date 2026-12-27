"""Independent Chromium profile and interactive first sign-in."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from .contracts import AppConfig, SelectorConfig
from .course_navigator import CourseNavigator


_PLAYBACK_ARGS = (
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--autoplay-policy=no-user-gesture-required",
)


def _on_chaoxing(url: str) -> bool:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return parsed.scheme in ("http", "https") and (
        host == "chaoxing.com" or host.endswith(".chaoxing.com")
    )


def _any_visible(page: Any, selectors: list[str]) -> bool:
    return any(
        element.is_visible()
        for selector in selectors
        for element in page.locator(selector).all()
    )


class AuthManager:
    def __init__(self, selectors: Optional[SelectorConfig] = None):
        self.selectors = selectors or SelectorConfig()

    def launch_context(self, playwright: Any, config: AppConfig) -> Any:
        profile = Path(config.profile_dir).expanduser().resolve()
        profile.mkdir(parents=True, exist_ok=True)
        options = dict(
            user_data_dir=str(profile),
            headless=config.headless,
            args=list(_PLAYBACK_ARGS),
        )
        launch = playwright.chromium.launch_persistent_context
        channels = {"msedge": ("msedge", "chrome"), "chrome": ("chrome",), "chromium": ()}
        for channel in channels.get(config.browser_channel, (config.browser_channel,)):
            try:
                return launch(channel=channel, **options)
            except Exception:
                # The requested browser may not be installed on this machine.
                continue
        return launch(**options)

    def is_logged_in(self, page: Any) -> bool:
        try:
            url = page.url
            if not _on_chaoxing(url) or any(
                pattern.lower() in url.lower() for pattern in self.selectors.login_url_patterns
            ):
                return False
            return not _any_visible(page, self.selectors.login_dom_selectors) and (
                _any_visible(page, self.selectors.logged_in_dom_selectors)
            )
        except Exception:
            # Redirects can destroy the current execution context mid-check.
            return False

    def ensure_logged_in(
        self,
        page: Any,
        config: AppConfig,
        prompt_fn: Optional[Callable[[str], None]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        timeout_sec: float = 600.0,
    ) -> bool:
        if not _on_chaoxing(page.url or ""):
            CourseNavigator(self.selectors).open_course(page, config.course_url)
        if self.is_logged_in(page):
            return True

        (prompt_fn or print)("请在打开的浏览器窗口中手动完成学习通登录和验证。")
        deadline = time.monotonic() + timeout_sec
        interval = max(0.1, config.human_wait_poll_sec)
        while (remaining := deadline - time.monotonic()) > 0:
            delay = min(interval, remaining)
            if sleep_fn is None:
                # Pump Playwright events during redirects so page.url stays current.
                page.wait_for_timeout(delay * 1000)
            else:
                sleep_fn(delay)
            if self.is_logged_in(page):
                return True
        return False
