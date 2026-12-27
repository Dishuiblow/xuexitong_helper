"""Course playback orchestration and course-scoped progress storage."""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from .contracts import (
    AppConfig,
    AuthAlertEvent,
    AuthManagerProtocol,
    BrowserSession,
    CourseInfo,
    CourseNavigatorProtocol,
    GuardDetectorProtocol,
    NotifierProtocol,
    PlayerControllerProtocol,
    RunCheckpoint,
    RunnerState,
    TaskUnit,
    VideoTask,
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


class _Cancelled(Exception):
    """User exited a terminal prompt."""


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

    def _answer(self, prompt: str) -> str:
        try:
            answer = self._input(prompt).strip()
        except (KeyboardInterrupt, EOFError):
            raise _Cancelled from None
        if answer.lower() in ("n", "no"):
            raise _Cancelled
        return answer

    def _prompt_select_course(self, courses: list[CourseInfo]) -> Optional[CourseInfo]:
        """Return None for a rescan. Keep pasted URLs out of terminal logs."""
        if courses:
            self._print("检测到以下课程：")
            for index, course in enumerate(courses, 1):
                teacher = f"（{course.teacher}）" if course.teacher else ""
                self._print(f"  [{index}] {course.title}{teacher}")
        else:
            self._print("未检测到课程列表，请先在 Edge 中登录并打开学习通首页/课程页（或直接粘贴课程链接）。")
        while True:
            answer = self._answer("请输入课程序号（输入 r 重新扫描，也可直接粘贴课程链接，输入 n 退出）：")
            if answer.lower() == "r":
                return None
            try:
                url = urlsplit(answer)
                if url.scheme in ("http", "https") and url.hostname and not any(
                    ch.isspace() for ch in answer
                ):
                    return CourseInfo(answer, "指定课程", answer)
                index = int(answer)
                if 1 <= index <= len(courses):
                    return courses[index - 1]
            except ValueError:
                pass
            self._print("请输入有效的课程序号、http(s) 课程链接、r 或 n。")

    def _prompt_select_speed(self, speeds: list[float]) -> float:
        self._print("本课可用倍速：")
        for index, speed in enumerate(speeds, 1):
            self._print(f"  [{index}] {speed:g}x")
        while True:
            answer = self._answer(
                "请输入倍速或序号（数字有歧义时优先倍速，#2 表示第 2 项，"
                f"回车默认最高 {speeds[-1]:g}x，输入 n 退出）："
            )
            if not answer:
                return speeds[-1]
            try:
                if not answer.startswith("#"):
                    speed = float(answer.lower().removesuffix("x"))
                    if speed in speeds:
                        return speed
                index = int(answer.removeprefix("#"))
                if 1 <= index <= len(speeds):
                    return speeds[index - 1]
            except ValueError:
                pass
            self._print("请选择列表中的倍速或序号。")

    def _choose_speed(self, page: Any, task: VideoTask) -> float:
        get_speeds = getattr(self.player, "get_available_speeds", None)
        available = get_speeds(page, task.frame) if callable(get_speeds) else []
        speeds = sorted({v for v in available if math.isfinite(v) and v > 0})
        target = self.config.target_speed
        if not speeds:
            self._print(f"未检测到倍速菜单，尝试使用 {target:g}x。")
        elif self.config.preserve_user_speed:
            target = self._prompt_select_speed(speeds)
        elif target > speeds[-1]:
            self._print(f"指定的 {target:g}x 超过可用上限，改用 {speeds[-1]:g}x。")
            target = speeds[-1]
        self._print(f"本课连播倍速 {target:g}x，遇到认证或弹题时请在 Edge 中手动处理。")
        return target

    def run_interactive(
        self, context: Any, *, max_cycles: Optional[int] = None
    ) -> RunnerState:
        """Run the course picker with an existing browser context."""
        return self._run_interactive(context, max_cycles=max_cycles)

    def _run_interactive(
        self, context: Any = None, *, max_cycles: Optional[int] = None,
        attach: Optional[Callable[[], BrowserSession]] = None,
    ) -> RunnerState:
        window = "Edge 窗口保持打开" if self.config.keep_browser_open else "Edge 窗口将关闭"
        self._print(f"已打开学习通。退出或完成后，{window}。")
        try:
            self._transition(RunnerState.LOGIN_REQUIRED)
            prompt = "请在 Edge 中登录学习通，已登录请按回车，输入 n 退出："
            while self._answer(prompt).lower() not in ("", "y", "yes"):
                self._print("请按回车继续或输入 n 退出。")

            while True:
                session = attach() if attach else None
                try:
                    active = session.context if session else context
                    try:
                        courses = self.navigator.list_courses(active)
                    except Exception as exc:
                        self._print(f"扫描课程失败：{exc}")
                        courses = []
                    if not courses and session is not None:
                        # Login and opening the course list must happen without CDP.
                        self.auth.disconnect_session(session)
                        session = None
                    course = self._prompt_select_course(courses)
                    if course is None:
                        continue
                    if attach and session is None:
                        session = attach()
                        active = session.context
                    self._checkpoint = load_checkpoint(self.config.state_file, course.url)
                    page = active.pages[-1] if active.pages else active.new_page()
                    page = self._open_catalog(page, course)
                    result = self._monitor(page, max_cycles, course)
                    if result != RunnerState.LOGIN_REQUIRED:
                        return result
                finally:
                    if session is not None:
                        self.auth.disconnect_session(session)
                self._answer("未能读取章节目录，请在 Edge 中登录后按回车重新扫描，输入 n 退出：")
        except _Cancelled:
            self._print(f"已退出，{window}。")
            self._transition(RunnerState.INIT)
            return self.state
        except Exception as exc:
            return self._fail(str(exc))

    def run_on_page(self, page: Any, *, max_cycles: Optional[int] = None) -> RunnerState:
        """Bound playback and human-verification polls together when testing."""
        try:
            self._select_checkpoint(self.config.course_url)
            self._transition(RunnerState.LOGIN_REQUIRED)
            if not self.auth.ensure_logged_in(page, self.config):
                return self._fail("登录失败或超时")
            return self._monitor(page, max_cycles)
        except Exception as exc:
            return self._fail(str(exc))

    def _open_catalog(self, page: Any, course: CourseInfo) -> Any:
        opened = self.navigator.open_course_chapters(page, course)
        return page if opened is None or isinstance(opened, bool) else opened

    def _scan_next(
        self, page: Any, reported: Optional[set[str]] = None,
    ) -> Optional[TaskUnit]:
        completed = set(self.checkpoint.completed_unit_ids)
        units = self.navigator.scan_units(page, completed)
        if reported is None:
            return self.navigator.find_next_unit(units, completed)
        if units and all(unit.order_key for unit in units):
            units = sorted(units, key=lambda unit: unit.order_key)
        completed = completed.union(unit.unit_id for unit in units if unit.completed)
        eligible = [unit for unit in units if unit.has_video]
        next_unit = self.navigator.find_next_unit(eligible, completed)
        skipped = []
        for unit in units:
            if unit == next_unit:
                break
            if unit.unit_id in reported:
                continue
            if unit.unit_id in completed:
                skipped.append(unit.title)
                reported.add(unit.unit_id)
            elif not unit.has_video:
                self._print(f"跳过无未完成视频的课时：{unit.title}")
                self._finish_unit(unit, reported)
        if skipped:
            summary = "、".join(skipped[:3]) + ("等" if len(skipped) > 3 else "")
            self._print(f"跳过 {len(skipped)} 个已完成课时：{summary}")
        return next_unit

    def _finish_unit(self, unit: TaskUnit, reported: set[str]) -> None:
        reported.add(unit.unit_id)
        self._checkpoint.last_unit_id = unit.unit_id
        if unit.unit_id not in self._checkpoint.completed_unit_ids:
            self._checkpoint.completed_unit_ids.append(unit.unit_id)
        self._transition(RunnerState.NEXT_UNIT)
        self._save()

    def _next_task(self, page: Any, completed: set[str]) -> Optional[VideoTask]:
        locate = getattr(self.player, "locate_unfinished_video_frame", None)
        if callable(locate):
            task = locate(page, completed.copy())
            if task is not None and (task.completed or task.task_id in completed):
                # A stale frame can remain visible after the player fires "ended".
                return next((
                    video for video in self.player.list_video_tasks(page)
                    if not video.completed and video.task_id not in completed
                ), None)
            return task
        if completed:
            return None
        frame = self.player.locate_video_frame(page)
        return VideoTask("legacy", frame) if frame is not None else None

    def _play(self, page: Any, task: Optional[VideoTask], speed: float) -> None:
        play_task = getattr(self.player, "ensure_video_task_playing", None)
        if task is not None and callable(play_task):
            play_task(page, task, target_speed=speed, muted=self.config.muted)
        else:
            self.player.ensure_playing_and_speed(page, target_speed=speed, muted=self.config.muted)

    def _monitor(
        self, page: Any, max_cycles: Optional[int], course: Optional[CourseInfo] = None,
    ) -> RunnerState:
        """Interactive courses use per-frame playback. Legacy page runs use one player."""
        config = self.config
        chosen_speed = config.target_speed
        speed_selected = False
        reported: set[str] = set()
        unit = None
        pending: Optional[AuthAlertEvent] = None
        cycles = 0
        in_unit = False
        while max_cycles is None or cycles < max_cycles:
            if unit is None:
                self._transition(RunnerState.SCANNING)
                if course is None and getattr(page, "url", None) != config.course_url:
                    self.navigator.open_course(page, config.course_url)
                unit = self._scan_next(page, reported if course else None)
                if unit is None and course and in_unit and course.url:
                    # The study sidebar may be empty or show only the current chapter.
                    page = self._open_catalog(page, course)
                    unit = self._scan_next(page, reported)
                if unit is None:
                    if course and not reported and not self.auth.is_logged_in(page):
                        # Pasted links can redirect to login before any units are visible.
                        self._transition(RunnerState.LOGIN_REQUIRED)
                        return self.state
                    self._transition(RunnerState.COMPLETED)
                    self._save()
                    if course:
                        self.notifier.notify_info("课程全部完成", f"《{course.title}》已完成所有视频。")
                    return self.state
                title = getattr(page, "title", "")
                course_title = course.title if course else (title() if callable(title) else title)
                if not self.navigator.navigate_to_unit(page, unit):
                    return self._fail(f"无法打开任务点 {unit.title}")
                in_unit = True
                self._checkpoint.last_unit_id = unit.unit_id
                self._transition(RunnerState.PLAYING)
                completed_tasks: set[str] = set()
                task = None
                position = None
                if course is None:
                    self._play(page, None, config.target_speed)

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
                position = None
                if task is not None or course is None:
                    self._play(page, task, chosen_speed)

            if course and task is None:
                task = self._next_task(page, completed_tasks)
                if task is None:
                    self._print(f"跳过无未完成视频的课时：{unit.title}")
                    self._finish_unit(unit, reported)
                    unit = None
                    continue
                if not speed_selected:
                    chosen_speed = self._choose_speed(page, task)
                    speed_selected = True
                self._play(page, task, chosen_speed)

            read_task = getattr(self.player, "read_video_task_status", None)
            if task is not None and callable(read_task):
                status = read_task(page, task)
            else:
                status = self.player.read_status(page)
            if status.ended:
                if task is not None:
                    self._print(f"视频已完成：{unit.title} / {task.title or task.task_id}")
                    completed_tasks.add(task.task_id)
                    task = self._next_task(page, completed_tasks)
                    if task is not None:
                        position = None
                        self._play(page, task, chosen_speed)
                        continue
                self._finish_unit(unit, reported)
                unit = None
                continue

            now = self._clock()
            stalled = False
            if position is None or position != status.current_time:
                position = status.current_time
                last_progress = now
            else:
                stalled = now - last_progress >= config.stall_timeout_sec
            if (
                abs(status.playback_rate - chosen_speed) > 0.05
                or not status.is_playing
                or status.muted != config.muted
                or (stalled and task is not None)
            ):
                self._play(page, task, chosen_speed)
            if stalled:
                if task is None:
                    self.player.recover_if_stalled(
                        page, status, stall_seconds=now - last_progress,
                        stall_timeout_sec=config.stall_timeout_sec,
                        target_speed=chosen_speed, muted=config.muted,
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
                    if self.config.interactive and not self.config.keep_browser_open:
                        self.navigator.open_course(page, self.config.course_url)
                        return self.run_interactive(context)
                    return self.run_on_page(page)
                finally:
                    context.close()
        except Exception as exc:
            return self._fail(str(exc))
