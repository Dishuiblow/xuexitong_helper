"""Control HTML video and document viewers through Playwright's synchronous API."""

from __future__ import annotations

import json
import math
import re
from collections import deque
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional, Sequence
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import Error

from .contracts import (
    DetectedVideoSession, PlaybackStatus, PptCompletionResult, PptTask, SelectorConfig, VideoTask,
)
from .guard_detector import is_work_url


_TIMEOUT_MS = 800
_PPT_EXTENSION = re.compile(r"\.(?:pptx?|pdf)\b", re.IGNORECASE)
_PPT_FINISHED = """element => {
    const card = element.closest('.ans-attach-ct');
    return !!card && (card.matches('.ans-job-finished') ||
        [...card.querySelectorAll('.ans-job-finished')].some(
            badge => badge.closest('.ans-attach-ct') === card));
}"""
_PPT_SCROLL = """({selectors, advance}) => {
    const candidates = [];
    for (const selector of selectors) {
        try { candidates.push(...document.querySelectorAll(selector)); }
        catch { /* Ignore non-CSS selector overrides. */ }
    }
    candidates.push(document.scrollingElement, document.body);
    const view = candidates.find(el => el && el.clientHeight > 0 &&
        el.scrollHeight > el.clientHeight && getComputedStyle(el).visibility === 'visible' &&
        (el === document.scrollingElement || !['visible', 'clip'].includes(getComputedStyle(el).overflowY)));
    if (!view) return null;
    const atBottom = () => view.scrollTop + view.clientHeight >= view.scrollHeight - 4;
    if (advance) {
        const step = Math.max(200, Math.floor(view.clientHeight * 0.8));
        view.scrollTop += step;
        if (atBottom()) view.scrollTop = view.scrollHeight;
        view.dispatchEvent(new Event('scroll', {bubbles: true}));
    }
    return atBottom();
}"""
_NEXT_DISABLED = """button => button.matches(
    ':disabled, [disabled], [aria-disabled="true"], .disabled, .disable, .is-disabled'
)"""
_PAGE_NUMBER = """() => {
    const page = document.querySelector(
        '#pageNumber, #pageNum, .pageNum, .page-number, .current-page, [aria-current="page"], [data-current-page]'
    );
    return page && (page.value || page.getAttribute('data-current-page') || page.textContent.trim());
}"""
_SPEED = re.compile(r"(\d+(?:\.\d+)?)\s*(?:x|×|倍速?)?", re.IGNORECASE)
_SNAPSHOT = """video => ({
    paused: video.paused, ended: video.ended,
    currentTime: video.currentTime, duration: video.duration,
    playbackRate: video.playbackRate, muted: video.muted
})"""
_TASK_FINISHED = """(element, selectors) => {
    const task = element.closest('.ans-attach-ct') || element.closest('.ans-job, [data-jobid]');
    if (!task) return null;
    if (task.classList.contains('ans-job-finished')) return true;
    return selectors.some(selector => {
        try {
            return [task, ...task.querySelectorAll(selector)].some(node =>
                (node.closest('.ans-attach-ct') || node.closest('.ans-job, [data-jobid]')) === task &&
                node.matches(selector) && node.getClientRects().length > 0 &&
                getComputedStyle(node).visibility === 'visible');
        } catch {
            // A configured Playwright selector may not be valid CSS.
            return false;
        }
    });
}"""


def _at_speed(rate: float, target: float) -> bool:
    # Include the tolerance boundary even after floating-point subtraction.
    return target - 0.05 <= rate <= target + 0.05


def _visible(frame: Any, selectors: list[str]) -> Iterator[Any]:
    for selector in selectors:
        try:
            for item in frame.locator(selector).all():
                if item.is_visible():
                    yield item
        except Error:
            # A selector may stop matching while the player rebuilds its controls.
            continue


def _option_speeds(item: Any) -> Iterator[float]:
    def labels() -> Iterator[str]:
        yield item.inner_text(timeout=_TIMEOUT_MS)
        for attr in ("data-speed", "data-rate", "value", "aria-label", "title"):
            yield item.get_attribute(attr, timeout=_TIMEOUT_MS) or ""

    for label in labels():
        match = _SPEED.fullmatch(label.strip())
        if match:
            yield float(match[1])


def _click(frame: Any, selectors: list[str]) -> bool:
    for item in _visible(frame, selectors):
        try:
            item.click(timeout=_TIMEOUT_MS)
            return True
        except Error:
            continue
    return False


def _speed_options(frame: Any, selectors: list[str]) -> Iterator[tuple[Any, float]]:
    for option in _visible(frame, selectors):
        try:
            if (
                option.get_attribute("disabled", timeout=_TIMEOUT_MS) is not None
                or option.get_attribute("aria-disabled", timeout=_TIMEOUT_MS) == "true"
            ):
                continue
            for speed in _option_speeds(option):
                yield option, speed
        except Error:
            continue


def _video(frame: Any) -> Any:
    return frame.locator("video:visible").first


def _document_children(frame: Any, children: Sequence[Any]) -> Sequence[Any]:
    """Frame attachment order can differ from DOM order after a card is inserted."""
    if len(children) < 2:
        return children
    ordered = []
    try:
        for node in frame.locator("iframe, frame").all():
            handle = node.element_handle(timeout=_TIMEOUT_MS)
            try:
                child = handle.content_frame()
                if child is not None:
                    ordered.append(child)
            finally:
                handle.dispose()
    except Error:
        return children
    return ordered or children


def _frames(page: Any, *, dom_order: bool = False) -> Iterator[Any]:
    pending = deque(getattr(page, "frames", ()))
    pending.appendleft(getattr(page, "main_frame", page))
    seen = set()
    while pending:
        frame = pending.popleft()
        if frame is None or id(frame) in seen:
            continue
        seen.add(id(frame))
        children = getattr(frame, "child_frames", ())
        if dom_order:
            children = _document_children(frame, children)
        pending.extendleft(reversed(children))
        yield frame


@contextmanager
def _iframe_element(frame: Any) -> Iterator[Any]:
    if getattr(frame, "parent_frame", None) is None:
        yield None
        return
    iframe = frame.frame_element()
    try:
        yield iframe
    finally:
        iframe.dispose()


def _iframe_attr(iframe: Any, key: str) -> str:
    value = iframe.get_attribute(key) if iframe is not None else None
    return value.strip() if isinstance(value, str) else ""


def _task_metadata(iframe: Any, url: str, index: int, *, ppt: bool = False) -> tuple[str, str]:
    def attr(key: str) -> str:
        return _iframe_attr(iframe, key)

    try:
        data = json.loads(attr("data") or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    query = {k.lower(): v for k, v in parse_qsl(urlsplit(url).query)}
    attr_id = (attr("jobid") or attr("objectid")) if ppt else (attr("objectid") or attr("jobid"))
    task_id = (
        attr_id or data.get("jobid") or data.get("objectId") or data.get("objectid")
        or query.get("jobid") or query.get("objectid") or f"{'ppt' if ppt else 'video'}-{index}"
    )
    title = attr("title") or data.get("name") or data.get("title") or query.get("title") or ""
    return str(task_id), str(title)


def _ppt_finished(frame: Any) -> bool:
    with _iframe_element(frame) as iframe:
        return iframe is not None and bool(iframe.evaluate(_PPT_FINISHED))


def _next_page(frame: Any, selectors: list[str]) -> tuple[Optional[Any], bool]:
    """Return an actionable control, or indicate a visible disabled last-page button."""
    disabled = False
    for button in _visible(frame, selectors):
        if not button.evaluate(_NEXT_DISABLED, timeout=_TIMEOUT_MS):
            return button, False
        disabled = True
    return None, disabled


def _unavailable(muted: bool, error: str) -> PlaybackStatus:
    return PlaybackStatus(False, False, 0.0, 0.0, 1.0, muted, error=error)


class PlayerController:
    def __init__(self, selectors: Optional[SelectorConfig] = None):
        self.selectors = selectors or SelectorConfig()
        self._target_speed = 2.0

    def list_video_tasks(self, page: Any) -> list[VideoTask]:
        tasks = []
        for frame in _frames(page):
            try:
                video = _video(frame)
                if not video.is_visible():
                    videos = frame.locator("video").all()
                    if not videos:
                        continue
                    video = videos[0]
                state = video.evaluate(_SNAPSHOT, timeout=_TIMEOUT_MS)
                index = len(tasks)
                with _iframe_element(frame) as iframe:
                    task_id, title = _task_metadata(iframe, getattr(frame, "url", ""), index)
                    completed = state["ended"] or self._wrapper_finished(iframe)
                tasks.append(VideoTask(task_id, frame, completed, index, title))
            except Error:
                # A card can detach independently while its siblings remain usable.
                continue
        return tasks

    def locate_unfinished_video_frame(
        self, page: Any, completed_task_ids: Optional[set[str]] = None
    ) -> Optional[VideoTask]:
        done = completed_task_ids or set()
        for task in self.list_video_tasks(page):
            if not task.completed and task.task_id not in done:
                return task
        return None

    def list_ppt_tasks(self, page: Any) -> list[PptTask]:
        tasks: list[PptTask] = []
        seen: set[str] = set()
        excluded = set()
        for frame in _frames(page, dom_order=True):
            try:
                url = frame.url
                with _iframe_element(frame) as iframe:
                    src = _iframe_attr(iframe, "src")
                    classes = _iframe_attr(iframe, "class")
                    location = f"{url} {src}".lower()
                    if (
                        id(getattr(frame, "parent_frame", None)) in excluded
                        or is_work_url(location) or "modules/video" in location
                        or "ans-insertvideo-online" in classes
                    ):
                        excluded.add(id(frame))
                        continue
                    if frame.locator("video").all():
                        continue
                    if not (
                        any(path in location for path in ("modules/pdf", "modules/ppt", "modules/doc"))
                        or "ans-insertdoc-online" in classes
                        or _PPT_EXTENSION.search(_iframe_attr(iframe, "data"))
                        or any(frame.locator(s).all() for s in self.selectors.ppt_scroll_selectors)
                    ):
                        continue
                    index = len(tasks)
                    task_id, title = _task_metadata(iframe, url if "?" in url else src, index, ppt=True)
                    if task_id in seen:
                        continue
                    completed = iframe is not None and bool(iframe.evaluate(_PPT_FINISHED))
                    tasks.append(PptTask(task_id, frame, completed, index, title))
                    seen.add(task_id)
            except Error:
                # A detached card should not hide its siblings.
                continue
        return tasks

    def locate_unfinished_ppt_task(
        self, page: Any, completed_task_ids: Optional[set[str]] = None
    ) -> Optional[PptTask]:
        done = completed_task_ids or set()
        for task in self.list_ppt_tasks(page):
            if not task.completed and task.task_id not in done:
                return task
        return None

    def complete_ppt_task(
        self,
        page: Any,
        task: PptTask,
        *,
        sleep_fn: Optional[Callable[[float], None]] = None,
        max_steps: int = 120,
    ) -> PptCompletionResult:
        frame = task.frame
        pages = 0

        def pause() -> None:
            if sleep_fn is None:
                page.wait_for_timeout(150)
            else:
                sleep_fn(0.15)

        def scroll(advance: bool) -> Optional[bool]:
            return frame.evaluate(_PPT_SCROLL, {
                "selectors": self.selectors.ppt_scroll_selectors, "advance": advance,
            })

        try:
            if task.completed or _ppt_finished(frame):
                return PptCompletionResult(True, True)
            for _ in range(max_steps):
                bottom = scroll(True)
                if bottom is not None:
                    pause()
                    # A lazy viewer can append another page in response to the scroll.
                    if not bottom or not scroll(False):
                        continue
                button, last = _next_page(frame, self.selectors.ppt_next_page_selectors)
                if button is None:
                    if bottom or last:
                        break
                    return PptCompletionResult(False, pages_advanced=pages, error="ppt_viewer_not_found")
                before = frame.evaluate(_PAGE_NUMBER)
                button.click(timeout=_TIMEOUT_MS)
                pause()
                button, last = _next_page(frame, self.selectors.ppt_next_page_selectors)
                if button is not None and before and frame.evaluate(_PAGE_NUMBER) == before:
                    if _ppt_finished(frame):
                        break
                    return PptCompletionResult(False, pages_advanced=pages, error="ppt_page_unchanged")
                pages += 1
                if button is None:
                    bottom = scroll(False)
                    if bottom or (last and bottom is None):
                        break
            else:
                return PptCompletionResult(False, pages_advanced=pages, error="ppt_max_steps")

            # Reaching the end is observable locally even if the card updates later.
            for check in range(3):
                if check:
                    pause()
                if _ppt_finished(frame):
                    break
            return PptCompletionResult(True, True, pages)
        except Exception as exc:
            return PptCompletionResult(False, pages_advanced=pages, error=str(exc))

    def locate_video_frame(self, page: Any) -> Optional[Any]:
        ready = []
        loading = None
        for frame in _frames(page):
            try:
                if _video(frame).is_visible():
                    ready.append(frame)
                elif loading is None and "ananas/modules/video" in getattr(frame, "url", ""):
                    loading = frame
            except Error:
                continue
        if not ready:
            return loading
        if len(ready) == 1:
            return ready[0]

        # A main-page preview may appear before the actual course modules.
        first = ready[0]
        if first is getattr(page, "main_frame", None) and any(
            "ananas/modules/video" in getattr(frame, "url", "") for frame in ready[1:]
        ):
            ready.append(ready.pop(0))
        for frame in ready:
            try:
                if not self._snapshot(frame, task_only=True).ended:
                    return frame
            except Error:
                continue
        return first

    def get_available_speeds(self, page: Any, frame: Optional[Any] = None) -> list[float]:
        if frame is None:
            frame = self.locate_video_frame(page)

        def read_options() -> list[float]:
            options = _speed_options(frame, self.selectors.speed_option_selectors)
            return sorted({speed for _, speed in options if 0.5 <= speed <= 2.0})

        if frame is not None:
            speeds = read_options()
            if not speeds and _click(frame, self.selectors.speed_menu_selectors):
                speeds = read_options()
            if speeds:
                return speeds
        return [1.0, 1.25, 1.5, 2.0]

    def find_active_video_session(self, context_or_pages: Any) -> DetectedVideoSession:
        """Inspect newest tabs first without changing the user's playback settings."""
        pages = getattr(context_or_pages, "pages", context_or_pages)
        candidate = None
        for page in reversed(list(pages)):
            try:
                if page.is_closed():
                    continue
                frame = self.locate_video_frame(page)
                if frame is None:
                    continue
                status = self._read_frame(frame)
                if status.error is not None:
                    # A video module can be present before its video has loaded.
                    continue
                ready = not status.ended and (status.is_playing or status.current_time > 0)
                if not ready and candidate is not None:
                    continue
                if ready:
                    reason = "已检测到视频已开启并正在播放"
                elif status.ended:
                    reason = "当前视频已播放完毕，请切换到未完成的视频节并点击播放"
                else:
                    reason = "已检测到视频元素但尚未开启播放，请先在 Edge 中点击播放并调好倍速"
                candidate = DetectedVideoSession(
                    is_ready=ready, page=page, frame=frame, page_url=page.url,
                    page_title=page.title(), status=status, reason=reason,
                )
                if ready:
                    return candidate
            except Error:
                # A tab can close or navigate during the scan.
                continue
        return candidate or DetectedVideoSession(
            is_ready=False,
            reason="未在当前 Edge 标签页中检测到视频，请先选好课程并进入具体视频页面",
        )

    def enforce_speed(self, frame: Any, target_speed: float = 2.0) -> tuple[bool, float]:
        self._target_speed = target_speed
        rate = 1.0
        try:
            video = _video(frame)
            if not video.is_visible():
                return False, rate

            def read_rate() -> float:
                return video.evaluate("video => video.playbackRate", timeout=_TIMEOUT_MS)

            rate = read_rate()
            if _at_speed(rate, target_speed):
                return True, rate

            def find_option() -> Optional[Any]:
                options = _speed_options(frame, self.selectors.speed_option_selectors)
                return next((item for item, speed in options if speed == target_speed), None)

            option = find_option()
            if option is None and _click(frame, self.selectors.speed_menu_selectors):
                option = find_option()
            if option is not None:
                try:
                    option.click(timeout=_TIMEOUT_MS)
                    rate = read_rate()
                except Error:
                    # A menu can disappear before its option receives the click.
                    pass
            if not _at_speed(rate, target_speed):
                video.evaluate(
                    "(video, rate) => { video.playbackRate = rate; }",
                    target_speed,
                    timeout=_TIMEOUT_MS,
                )
                rate = read_rate()
            return _at_speed(rate, target_speed), rate
        except Error:
            return False, rate

    def _wrapper_finished(self, iframe: Any) -> bool:
        return iframe is not None and bool(
            iframe.evaluate(_TASK_FINISHED, self.selectors.finished_badge_selectors)
        )

    def _has_finished_badge(self, frame: Any, task_only: bool) -> bool:
        with _iframe_element(frame) as iframe:
            if task_only or iframe is not None:
                return self._wrapper_finished(iframe)

        # Legacy standalone players can display their badge beside the video.
        selectors = self.selectors.finished_badge_selectors
        if any(_visible(frame, selectors)):
            scoped = _video(frame).evaluate(_TASK_FINISHED, selectors, timeout=_TIMEOUT_MS)
            return scoped is not False
        return False

    def _snapshot(self, frame: Any, *, task_only: bool = False) -> PlaybackStatus:
        state = _video(frame).evaluate(_SNAPSHOT, timeout=_TIMEOUT_MS)
        current = state["currentTime"]
        duration = state["duration"] or 0.0
        if not math.isfinite(duration):
            duration = 0.0
        ended = (
            state["ended"]
            or (not task_only and duration > 0 and current >= duration - 1.5)
            or self._has_finished_badge(frame, task_only)
        )
        return PlaybackStatus(
            is_playing=not state["paused"] and not ended,
            ended=ended,
            current_time=current,
            duration=duration,
            playback_rate=state["playbackRate"],
            muted=state["muted"],
            speed_applied=_at_speed(state["playbackRate"], self._target_speed),
        )

    def read_status(self, page: Any) -> PlaybackStatus:
        return self._read_frame(self.locate_video_frame(page))

    def read_video_task_status(self, page: Any, task: VideoTask) -> PlaybackStatus:
        return self._read_frame(task.frame, task_only=True)

    def _read_frame(self, frame: Any, *, task_only: bool = False) -> PlaybackStatus:
        if frame is None:
            return _unavailable(False, "video_frame_not_found")
        try:
            if _video(frame).is_visible():
                return self._snapshot(frame, task_only=task_only)
        except Error:
            return _unavailable(False, "video_read_failed")
        return _unavailable(False, "video_not_found")

    def _control(
        self, frame: Any, target_speed: float, muted: bool, *,
        recovering: bool = False, task_only: bool = False,
    ) -> tuple[PlaybackStatus, bool]:
        if frame is None:
            return _unavailable(muted, "video_frame_not_found"), False

        attempted = False
        self._target_speed = target_speed
        try:
            video = _video(frame)
            if not video.is_visible():
                return _unavailable(muted, "video_not_found"), False
            status = self._snapshot(frame, task_only=task_only)
            if status.ended:
                return status, False

            video.evaluate("(video, muted) => { video.muted = muted; }", muted, timeout=_TIMEOUT_MS)
            if not status.is_playing or recovering:
                # Avoid toggling an already playing video to paused during buffering.
                clicked = not status.is_playing and _click(frame, self.selectors.play_button_selectors)
                attempted = True
                if not clicked or video.evaluate("video => video.paused", timeout=_TIMEOUT_MS):
                    # A play promise can stay pending for the entire buffering period.
                    video.evaluate(
                        "video => { if (!video.ended) video.play().catch(() => {}); }",
                        timeout=_TIMEOUT_MS,
                    )
            self.enforce_speed(frame, target_speed)
            return self._snapshot(frame, task_only=task_only), attempted
        except Error:
            return _unavailable(muted, "video_control_failed"), attempted

    def ensure_playing_and_speed(
        self, page: Any, target_speed: float = 2.0, muted: bool = True
    ) -> PlaybackStatus:
        status, _ = self._control(self.locate_video_frame(page), target_speed, muted)
        return status

    def ensure_video_task_playing(
        self, page: Any, task: VideoTask, target_speed: float = 2.0, muted: bool = True
    ) -> PlaybackStatus:
        status, _ = self._control(task.frame, target_speed, muted, task_only=True)
        return status

    def recover_if_stalled(
        self,
        page: Any,
        status: PlaybackStatus,
        stall_seconds: float,
        stall_timeout_sec: float,
        target_speed: float = 2.0,
        muted: bool = True,
    ) -> bool:
        if status.ended or stall_seconds < stall_timeout_sec:
            return False
        _, attempted = self._control(self.locate_video_frame(page), target_speed, muted, recovering=True)
        return attempted
