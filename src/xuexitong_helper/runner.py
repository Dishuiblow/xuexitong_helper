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
    BrowserSession,
    CourseNavigatorProtocol,
    DetectedVideoSession,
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
        sleep_fn: Optional[Callable[[float], None]] = None,
        clock_fn: Callable[[], float] = time.monotonic,
        log_fn: Optional[Callable[[str], None]] = None,
        input_fn: Callable[[str], str] = input,
        print_fn: Callable[[str], None] = print,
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
        self._input = input_fn
        self._print = print_fn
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

    def _select_checkpoint(self, course_url: str) -> None:
        if self.checkpoint.course_url != course_url:
            self._checkpoint = load_checkpoint(self.config.state_file, course_url)

    def _resolve_selected_unit(self, selected: TaskUnit, units: list[TaskUnit]) -> None:
        """Replace the tab's temporary ID only when the catalog match is unique."""
        matches = [u for u in units if selected.url and u.url == selected.url]
        if not matches:
            matches = [u for u in units if not u.url and u.title == selected.title]
        if len(matches) != 1 or matches[0].unit_id == selected.unit_id:
            return
        catalog_id = matches[0].unit_id
        ids = self.checkpoint.completed_unit_ids
        ids.remove(selected.unit_id)
        if catalog_id not in ids:
            ids.append(catalog_id)
        self.checkpoint.last_unit_id = catalog_id
        self._save()

    def _next_unit(self, page: Any, selected: Optional[TaskUnit]) -> Optional[TaskUnit]:
        self._transition(RunnerState.SCANNING)
        if selected is None and getattr(page, "url", None) != self.config.course_url:
            self.navigator.open_course(page, self.config.course_url)
        completed = set(self.checkpoint.completed_unit_ids)
        units = self.navigator.scan_units(page, completed)
        if selected is not None and self.checkpoint.last_unit_id == selected.unit_id:
            self._resolve_selected_unit(selected, units)
            completed = set(self.checkpoint.completed_unit_ids)
        return self.navigator.find_next_unit(units, completed)

    def _play(self, page: Any, target_speed: float) -> None:
        self.player.ensure_playing_and_speed(
            page, target_speed=target_speed, muted=self.config.muted
        )

    def _wait(self, page: Any, seconds: float) -> None:
        if self._sleep is not None:
            self._sleep(seconds)
            return
        wait = getattr(page, "wait_for_timeout", None)
        if callable(wait):
            try:
                wait(seconds * 1000)
                return
            except Exception:
                # A tab may close while Playwright is dispatching events.
                pass
        time.sleep(seconds)

    def _print_tabs(self, context: Any) -> None:
        try:
            pages = list(context.pages)
        except Exception:
            self._print("无法读取当前标签页。")
            return
        self._print(f"当前检测到 {len(pages)} 个标签页：")
        for index, page in enumerate(pages, 1):
            # Login redirects can contain sensitive query parameters.
            url = ""
            try:
                url = (page.url or "").split("?", 1)[0].split("#", 1)[0]
                title = page.title() if callable(page.title) else page.title
            except Exception:
                title = "无法读取标题"
            self._print(f"  {index}. {title} {url}")

    def run_interactive(
        self, context: Any, *, max_cycles: Optional[int] = None
    ) -> RunnerState:
        """Wait for a manually started video and monitor its tab in place."""
        return self._run_interactive(context, max_cycles=max_cycles)

    def _run_interactive(
        self, context: Any = None, *, max_cycles: Optional[int] = None,
        attach: Optional[Callable[[], BrowserSession]] = None,
    ) -> RunnerState:
        keep_open = self.config.keep_browser_open
        window = "Edge 窗口保持打开" if keep_open else "Edge 窗口将关闭"
        self._print(f"已在独立 Edge 窗口打开学习通。退出或完成后，{window}。")
        self._print("请在 Edge 中登录学习通，选好课程并进入视频页，调好倍速后点击播放。")
        exit_hint = "Edge 将保持打开" if keep_open else "Edge 将关闭"
        prompt = f"是否已选好课、调好倍速并开启视频？输入 y 检测并启动，输入 n 退出（{exit_hint}）[y/n]: "
        while True:
            try:
                answer = self._input(prompt).strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = "n"
            if answer in ("n", "no"):
                self._print(f"已退出，{window}。")
                self._state = RunnerState.INIT
                return self.state
            if answer not in ("y", "yes"):
                self._print("请输入 y 或 n")
                continue
            session = attach() if attach is not None else None
            try:
                active_context = session.context if session is not None else context
                try:
                    detected = self.player.find_active_video_session(active_context)
                except Exception as exc:
                    self._print(f"检测未通过：{exc}")
                    continue
                if not detected.is_ready or detected.page is None:
                    self._print(f"检测未通过：{detected.reason}")
                    if session is not None:
                        self._print_tabs(active_context)
                    continue
                return self._monitor_detected(detected, max_cycles)
            finally:
                if session is not None:
                    self.auth.disconnect_session(session)

    def _monitor_detected(
        self, detected: DetectedVideoSession, max_cycles: Optional[int]
    ) -> RunnerState:
        target_speed = self.config.target_speed
        rate = detected.status.playback_rate if detected.status else target_speed
        if self.config.preserve_user_speed and rate > 0:
            target_speed = rate
        url = detected.page_url
        title = detected.page_title or url or "当前视频"
        selected = TaskUnit(unit_id=url or title, title=title, url=url)
        self._print(f"已检测到《{title}》，当前倍速 {rate:g}x，连播倍速 {target_speed:g}x。")
        self._print("已开启后台接管与非登录认证提醒。遇到验证或弹题时，请在 Edge 中手动处理。")
        try:
            self._select_checkpoint(url or self.config.course_url)
            return self._monitor(detected.page, max_cycles, target_speed, selected)
        except Exception as exc:
            return self._fail(str(exc))

    def run_on_page(self, page: Any, *, max_cycles: Optional[int] = None) -> RunnerState:
        """Bound playback and human-verification polls together when testing."""
        try:
            self._select_checkpoint(self.config.course_url)
            self._transition(RunnerState.LOGIN_REQUIRED)
            if not self.auth.ensure_logged_in(page, self.config):
                return self._fail("登录失败或超时")
            return self._monitor(page, max_cycles, self.config.target_speed)
        except Exception as exc:
            return self._fail(str(exc))

    def _monitor(
        self, page: Any, max_cycles: Optional[int], target_speed: float,
        selected: Optional[TaskUnit] = None,
    ) -> RunnerState:
        config = self.config
        unit = selected
        position = None
        if unit is not None:
            course_title = unit.title
            self._checkpoint.last_unit_id = unit.unit_id
            self._transition(RunnerState.PLAYING)
        pending: Optional[AuthAlertEvent] = None
        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            starting_next = unit is None and selected is not None
            if unit is None:
                unit = self._next_unit(page, selected)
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
                if selected is None:
                    self._play(page, target_speed)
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
                    self._wait(page, config.human_wait_poll_sec)
                    continue
                pending = None
                self._transition(RunnerState.PLAYING)
                self._play(page, target_speed)
                # Time spent waiting for the user is never a playback stall.
                position = None
            elif starting_next:
                # Check the new chapter for verification before touching its player.
                self._play(page, target_speed)

            status = self.player.read_status(page)
            if status.ended:
                if unit.unit_id not in self._checkpoint.completed_unit_ids:
                    self._checkpoint.completed_unit_ids.append(unit.unit_id)
                self._transition(RunnerState.NEXT_UNIT)
                self._save()
                unit = None
                continue

            if (
                abs(status.playback_rate - target_speed) > 0.05
                or not status.is_playing
                or status.muted != config.muted
            ):
                self._play(page, target_speed)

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
                    target_speed=target_speed,
                    muted=config.muted,
                )
                last_progress = self._clock()
            self._wait(page, config.poll_interval_sec)
        return self.state

    @staticmethod
    def _first_page(context: Any) -> Any:
        pages = context.pages
        return pages[0] if pages else context.new_page()

    def run(self, playwright_factory: Optional[Callable[[], Any]] = None) -> RunnerState:
        try:
            if playwright_factory is None:
                from playwright.sync_api import sync_playwright

                playwright_factory = sync_playwright
            with playwright_factory() as playwright:
                if (
                    self.config.keep_browser_open and self.config.interactive
                    and callable(getattr(self.auth, "start_detached_browser", None))
                    and callable(getattr(self.auth, "attach_detached_session", None))
                ):
                    session = self.auth.start_detached_browser(self.config)
                    return self._run_interactive(
                        attach=lambda: self.auth.attach_detached_session(playwright, session)
                    )

                if self.config.keep_browser_open and hasattr(self.auth, "launch_detached_session"):
                    session = self.auth.launch_detached_session(playwright, self.config)
                    try:
                        if self.config.interactive:
                            return self.run_interactive(session.context)
                        return self.run_on_page(self._first_page(session.context))
                    finally:
                        self.auth.disconnect_session(session)

                context = self.auth.launch_context(playwright, self.config)
                try:
                    page = self._first_page(context)
                    if (
                        self.config.interactive and not self.config.keep_browser_open
                        and hasattr(self.player, "find_active_video_session")
                    ):
                        self.navigator.open_course(page, self.config.course_url)
                        return self.run_interactive(context)
                    return self.run_on_page(page)
                finally:
                    context.close()
        except Exception as exc:
            return self._fail(str(exc))
