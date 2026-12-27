"""Control the visible HTML video through Playwright's synchronous API."""

from __future__ import annotations

import math
import re
from collections import deque
from typing import Any, Iterator, Optional

from playwright.sync_api import Error

from .contracts import DetectedVideoSession, PlaybackStatus, SelectorConfig


_TIMEOUT_MS = 800
_SPEED = re.compile(r"(\d+(?:\.\d+)?)\s*(?:x|×|倍速?)?", re.IGNORECASE)
_SNAPSHOT = """video => ({
    paused: video.paused, ended: video.ended,
    currentTime: video.currentTime, duration: video.duration,
    playbackRate: video.playbackRate, muted: video.muted
})"""
_TASK_FINISHED = """(element, selectors) => {
    const task = element.closest('.ans-attach-ct, .ans-job, [data-jobid]');
    if (!task) return null;
    return selectors.some(selector => {
        try {
            return [task, ...task.querySelectorAll(selector)].some(node =>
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


def _matches_speed(item: Any, target: float) -> bool:
    def labels() -> Iterator[str]:
        yield item.inner_text(timeout=_TIMEOUT_MS)
        for attr in ("data-speed", "data-rate", "value", "aria-label", "title"):
            yield item.get_attribute(attr, timeout=_TIMEOUT_MS) or ""

    for label in labels():
        match = _SPEED.fullmatch(label.strip())
        if match and float(match[1]) == target:
            return True
    return False


def _click(frame: Any, selectors: list[str], speed: Optional[float] = None) -> bool:
    for item in _visible(frame, selectors):
        try:
            if speed is None or _matches_speed(item, speed):
                item.click(timeout=_TIMEOUT_MS)
                return True
        except Error:
            continue
    return False


def _video(frame: Any) -> Any:
    return frame.locator("video:visible").first


def _unavailable(muted: bool, error: str) -> PlaybackStatus:
    return PlaybackStatus(False, False, 0.0, 0.0, 1.0, muted, error=error)


class PlayerController:
    def __init__(self, selectors: Optional[SelectorConfig] = None):
        self.selectors = selectors or SelectorConfig()
        self._target_speed = 2.0

    def locate_video_frame(self, page: Any) -> Optional[Any]:
        pending = deque(getattr(page, "frames", ()))
        pending.appendleft(getattr(page, "main_frame", page))
        seen = set()
        fallback = loading = None
        while pending:
            frame = pending.popleft()
            if frame is None or id(frame) in seen:
                continue
            seen.add(id(frame))
            pending.extend(getattr(frame, "child_frames", ()))
            preferred = "ananas/modules/video" in getattr(frame, "url", "")
            if not preferred and fallback is not None:
                continue
            try:
                if _video(frame).is_visible():
                    if preferred:
                        return frame
                    fallback = frame
                elif preferred and loading is None:
                    loading = frame
            except Error:
                continue
        return fallback or loading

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
                status = self.read_status(page)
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

            _click(frame, self.selectors.speed_menu_selectors)
            if _click(frame, self.selectors.speed_option_selectors, target_speed):
                rate = read_rate()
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

    def _has_finished_badge(self, frame: Any) -> bool:
        selectors = self.selectors.finished_badge_selectors
        if any(_visible(frame, selectors)):
            scoped = _video(frame).evaluate(_TASK_FINISHED, selectors, timeout=_TIMEOUT_MS)
            if scoped is not False:
                return True

        # A course page can contain badges for many other lessons. Only inspect
        # the task wrapping this iframe when looking outside the player.
        if getattr(frame, "parent_frame", None) is None:
            return False
        iframe = frame.frame_element()
        try:
            return bool(iframe.evaluate(_TASK_FINISHED, selectors))
        finally:
            iframe.dispose()

    def _snapshot(self, frame: Any) -> PlaybackStatus:
        state = _video(frame).evaluate(_SNAPSHOT, timeout=_TIMEOUT_MS)
        current = state["currentTime"]
        duration = state["duration"] or 0.0
        if not math.isfinite(duration):
            duration = 0.0
        ended = (
            state["ended"]
            or (duration > 0 and current >= duration - 1.5)
            or self._has_finished_badge(frame)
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
        frame = self.locate_video_frame(page)
        if frame is None:
            return _unavailable(False, "video_frame_not_found")
        try:
            if _video(frame).is_visible():
                return self._snapshot(frame)
        except Error:
            return _unavailable(False, "video_read_failed")
        return _unavailable(False, "video_not_found")

    def _control(
        self, page: Any, target_speed: float, muted: bool, *, recovering: bool
    ) -> tuple[PlaybackStatus, bool]:
        frame = self.locate_video_frame(page)
        if frame is None:
            return _unavailable(muted, "video_frame_not_found"), False

        attempted = False
        self._target_speed = target_speed
        try:
            video = _video(frame)
            if not video.is_visible():
                return _unavailable(muted, "video_not_found"), False
            status = self._snapshot(frame)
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
            return self._snapshot(frame), attempted
        except Error:
            return _unavailable(muted, "video_control_failed"), attempted

    def ensure_playing_and_speed(
        self, page: Any, target_speed: float = 2.0, muted: bool = True
    ) -> PlaybackStatus:
        status, _ = self._control(page, target_speed, muted, recovering=False)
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
        _, attempted = self._control(page, target_speed, muted, recovering=True)
        return attempted
