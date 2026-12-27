"""Independent Chromium profile and interactive first sign-in."""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import time
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from .contracts import AppConfig, BrowserSession, SelectorConfig
from .course_navigator import CourseNavigator


_PLAYBACK_ARGS = (
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--autoplay-policy=no-user-gesture-required",
)


def resolve_browser_executable(config: AppConfig) -> str:
    """Prefer an explicit binary, then the requested browser and its fallback."""
    if config.browser_executable:
        executable = Path(config.browser_executable).expanduser()
        if executable.is_file():
            return str(executable.resolve())

    edge = (
        (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
         r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        ("msedge", "msedge.exe"),
    )
    chrome = (
        (r"C:\Program Files\Google\Chrome\Application\chrome.exe",
         r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ("chrome",),
    )
    browsers = (chrome, edge) if config.browser_channel == "chrome" else (edge, chrome)
    for paths, names in browsers:
        for path in paths:
            if Path(path).is_file():
                return path
        for name in names:
            if executable_path := shutil.which(name):
                return executable_path
    raise FileNotFoundError("未找到 Microsoft Edge 或 Google Chrome，请设置 browser_executable 路径。")


def _cdp_ready(port: int) -> bool:
    # Probe loopback directly, even when the user has an HTTP proxy configured.
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=0.5)) as connection:
            connection.request("GET", "/json/version")
            return connection.getresponse().status == 200
    except (OSError, HTTPException):
        return False


def _start_browser(config: AppConfig, port: int) -> subprocess.Popen:
    executable = resolve_browser_executable(config)
    profile = Path(config.profile_dir).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    args = [
        executable,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        *_PLAYBACK_ARGS,
        "--headless=new" if config.headless else "--new-window",
        config.course_url or "https://i.chaoxing.com/",
    ]
    if sys.platform == "win32":
        options = dict(creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        options = dict(start_new_session=True)
    return subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, **options,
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

    def launch_detached_session(self, playwright: Any, config: AppConfig) -> BrowserSession:
        port = config.cdp_port
        if port is None:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
        elif not 1 <= port <= 65535:
            raise ValueError("cdp_port 必须在 1 到 65535 之间")

        cdp_url = f"http://127.0.0.1:{port}"
        reuse = config.cdp_port is not None and _cdp_ready(port)
        process = None if reuse else _start_browser(config, port)
        try:
            if process is not None:
                deadline = time.monotonic() + 20
                while not _cdp_ready(port):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待浏览器 CDP 就绪超时：{cdp_url}")
                    time.sleep(0.2)
            browser = playwright.chromium.connect_over_cdp(cdp_url)
            contexts = browser.contexts
            context = contexts[0] if contexts else browser.new_context()
            return BrowserSession(
                context=context, browser=browser, process=process, cdp_url=cdp_url,
                detached=True, reused_existing=reuse,
            )
        except BaseException:
            # Only a failed launch owns a process to clean up, including on Ctrl+C.
            if process is not None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise

    def disconnect_session(self, session: BrowserSession) -> None:
        if session.detached:
            # Closing the CDP client preserves the browser and its default context.
            if session.browser is not None:
                session.browser.close()
        else:
            session.context.close()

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
