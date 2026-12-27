"""Course playback orchestration and course-scoped progress storage."""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable, Optional

from .contracts import (
    AppConfig,
    AuthAlertEvent,
    AuthManagerProtocol,
    CourseNavigatorProtocol,
    GuardDetectorProtocol,
    NotifierProtocol,
    PlayerControllerProtocol,
    RunCheckpoint,
    RunnerState,
    TaskUnit,
)


def load_checkpoint(path: str | Path, course_url: str) -> RunCheckpoint:
    """Ignore missing, malformed or unrelated progress, but surface I/O failures."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("course_url") == course_url:
            checkpoint = RunCheckpoint(**data)
            ids = checkpoint.completed_unit_ids
            if isinstance(ids, list) and all(isinstance(item, str) for item in ids):
                return checkpoint
    except (FileNotFoundError, ValueError, TypeError):
        pass
    return RunCheckpoint(course_url=course_url)


def save_checkpoint(path: str | Path, checkpoint: RunCheckpoint) -> None:
    """Replace the file only after the full JSON has been written and closed."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=target.parent, delete=False
    )
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(asdict(checkpoint), stream, ensure_ascii=False, indent=2)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


class CourseRunner:
    def __init__(
        self,
        config: AppConfig,
        auth: AuthManagerProtocol,
        navigator: CourseNavigatorProtocol,
        player: PlayerControllerProtocol,
        guard: GuardDetectorProtocol,
        notifier: NotifierProtocol,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self.auth = auth
        self.navigator = navigator
        self.player = player
        self.guard = guard
        self.notifier = notifier
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._log = log_fn
        self._state = RunnerState.INIT
        self._checkpoint = load_checkpoint(config.state_file, config.course_url)

    @property
    def state(self) -> RunnerState:
        return self._state

    @property
    def checkpoint(self) -> RunCheckpoint:
        return self._checkpoint

    def _transition(self, state: RunnerState) -> None:
        self._state = state
        self._checkpoint.last_state = state.value
        if self._log:
            self._log(state.value)

    def _save(self) -> None:
        self._checkpoint.updated_at = datetime.now(timezone.utc).isoformat()
        save_checkpoint(self.config.state_file, self._checkpoint)

    def _fail(self, message: str) -> RunnerState:
        self._transition(RunnerState.ERROR)
        if self._log:
            self._log(message)
        return self.state

    def _next_unit(self, page: Any) -> Optional[TaskUnit]:
        self._transition(RunnerState.SCANNING)
        if getattr(page, "url", None) != self.config.course_url:
            self.navigator.open_course(page, self.config.course_url)
        completed = set(self.checkpoint.completed_unit_ids)
        units = self.navigator.scan_units(page, completed)
        return self.navigator.find_next_unit(units, completed)

    def _play(self, page: Any) -> None:
        self.player.ensure_playing_and_speed(
            page, target_speed=self.config.target_speed, muted=self.config.muted
        )

    def run_on_page(self, page: Any, *, max_cycles: Optional[int] = None) -> RunnerState:
        """Bound playback and human-verification polls together when testing."""
        try:
            self._transition(RunnerState.LOGIN_REQUIRED)
            if not self.auth.ensure_logged_in(page, self.config):
                return self._fail("登录失败或超时")
            return self._monitor(page, max_cycles)
        except Exception as exc:
            return self._fail(str(exc))

    def _monitor(self, page: Any, max_cycles: Optional[int]) -> RunnerState:
        config = self.config
        unit: Optional[TaskUnit] = None
        pending: Optional[AuthAlertEvent] = None
        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            if unit is None:
                unit = self._next_unit(page)
                if unit is None:
                    self._transition(RunnerState.COMPLETED)
                    self._save()
                    return self.state
                title = getattr(page, "title", "")
                course_title = title() if callable(title) else title
                if not self.navigator.navigate_to_unit(page, unit):
                    return self._fail(f"无法打开任务点 {unit.title}")
                self._checkpoint.last_unit_id = unit.unit_id
                self._transition(RunnerState.PLAYING)
                self._play(page)
                position = None

            cycles += 1
            if pending is None:
                pending = self.guard.detect_non_login_auth(
                    page,
                    is_initial_login_phase=False,
                    course_title=course_title,
                    unit_title=unit.title,
                )
                if pending is not None:
                    self._transition(RunnerState.WAITING_HUMAN)
                    result = self.notifier.notify_auth_required(pending)
                    if result.error and self._log:
                        self._log(result.error)

            if pending is not None:
                if not self.guard.is_auth_cleared(page, pending):
                    self._sleep(config.human_wait_poll_sec)
                    continue
                pending = None
                self._transition(RunnerState.PLAYING)
                self._play(page)
                # Time spent waiting for the user is never a playback stall.
                position = None

            status = self.player.read_status(page)
            if status.ended:
                self._checkpoint.completed_unit_ids.append(unit.unit_id)
                self._transition(RunnerState.NEXT_UNIT)
                self._save()
                unit = None
                continue

            if (
                abs(status.playback_rate - config.target_speed) > 0.05
                or not status.is_playing
                or status.muted != config.muted
            ):
                self._play(page)

            now = self._clock()
            if position is None or position != status.current_time:
                position = status.current_time
                last_progress = now
            elif now - last_progress >= config.stall_timeout_sec:
                self.player.recover_if_stalled(
                    page,
                    status,
                    stall_seconds=now - last_progress,
                    stall_timeout_sec=config.stall_timeout_sec,
                    target_speed=config.target_speed,
                    muted=config.muted,
                )
                last_progress = self._clock()
            self._sleep(config.poll_interval_sec)
        return self.state

    def run(self, playwright_factory: Optional[Callable[[], Any]] = None) -> RunnerState:
        try:
            if playwright_factory is None:
                from playwright.sync_api import sync_playwright

                playwright_factory = sync_playwright
            with playwright_factory() as playwright:
                context = self.auth.launch_context(playwright, self.config)
                try:
                    pages = context.pages
                    page = pages[0] if pages else context.new_page()
                    return self.run_on_page(page)
                finally:
                    context.close()
        except Exception as exc:
            return self._fail(str(exc))
