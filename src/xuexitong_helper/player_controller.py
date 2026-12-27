"""Control the visible HTML video through Playwright's synchronous API."""

from __future__ import annotations

import json
import math
import re
from collections import deque
from contextlib import contextmanager
from typing import Any, Iterator, Optional
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import Error

from .contracts import DetectedVideoSession, PlaybackStatus, SelectorConfig, VideoTask


_TIMEOUT_MS = 800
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


def _frames(page: Any) -> Iterator[Any]:
    pending = deque(getattr(page, "frames", ()))
    pending.appendleft(getattr(page, "main_frame", page))
    seen = set()
    while pending:
        frame = pending.popleft()
        if frame is None or id(frame) in seen:
            continue
        seen.add(id(frame))
        pending.extendleft(reversed(getattr(frame, "child_frames", ())))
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


def _task_metadata(iframe: Any, url: str, index: int) -> tuple[str, str]:
    def attr(key: str) -> str:
        value = iframe.get_attribute(key) if iframe is not None else None
        return value.strip() if isinstance(value, str) else ""

    try:
        data = json.loads(attr("data") or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    query = {k.lower(): v for k, v in parse_qsl(urlsplit(url).query)}
    task_id = (
        attr("objectid") or attr("jobid") or data.get("jobid") or data.get("objectId")
        or data.get("objectid") or query.get("jobid") or query.get("objectid") or f"video-{index}"
    )
    title = attr("title") or data.get("name") or data.get("title") or query.get("title") or ""
    return str(task_id), str(title)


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
