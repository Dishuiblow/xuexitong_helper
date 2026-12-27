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
from urllib.parse import parse_qsl, urlsplit

from .contracts import (
    AppConfig,
    AuthAlertEvent,
    AuthManagerProtocol,
    BrowserSession,
    ChapterPageMatch,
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

    def _on_task_tab(self, page: Any) -> bool:
        check = getattr(self.navigator, "is_on_task_tab", None)
        return callable(check) and check(page) is True

    def _find_chapter_page(self, context: Any) -> ChapterPageMatch:
        find = getattr(self.navigator, "find_chapter_page", None)
        if callable(find):
            return find(context)

        # Older navigators can only inspect one page at a time.
        on_task_tab = False
        for page in reversed(context.pages):
            try:
                if self._on_task_tab(page):
                    on_task_tab = True
                    continue
                units = self.navigator.scan_units(page, set())
                if units:
                    title = getattr(page, "title", "")
                    return ChapterPageMatch(
                        found=True, page=page, page_url=page.url,
                        page_title=title() if callable(title) else title, units=units,
                    )
            except Exception:
                # A closed or navigating tab should not hide another open catalog.
                continue
        return ChapterPageMatch(False, on_task_tab=on_task_tab, reason="未找到可读取的章节目录。")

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
        """Scan user-opened chapter tabs in an existing browser context."""
        return self._run_interactive(context, max_cycles=max_cycles)

    def _run_interactive(
        self, context: Any = None, *, max_cycles: Optional[int] = None,
        attach: Optional[Callable[[], BrowserSession]] = None,
    ) -> RunnerState:
        window = "Edge 窗口保持打开" if self.config.keep_browser_open else "Edge 窗口将关闭"
        self._print(f"已打开独立 Edge 窗口。退出或完成后，{window}。")
        self._print("请登录学习通，进入目标课程，点击左侧「章节」打开章节目录。")
        prompt = "请在 Edge 中进入目标课程的「章节」页面，准备好后按回车开始扫描（输入 n 退出）："
        try:
            while True:
                self._transition(RunnerState.LOGIN_REQUIRED)
                while self._answer(prompt).lower() not in ("", "y", "yes", "r"):
                    self._print("请按回车开始扫描或输入 n 退出。")
                session = attach() if attach else None
                try:
                    self._transition(RunnerState.SCANNING)
                    try:
                        match = self._find_chapter_page(session.context if session else context)
                    except Exception as exc:
                        self._print(f"扫描章节失败，请重试：{exc}")
                        continue
                    if not match.found or not match.units or match.on_task_tab or match.page is None:
                        self._print(match.reason or "未找到可读取的章节目录。")
                        if match.on_task_tab:
                            self._print("当前在「任务/作业」页，请切换到左侧「章节」页再按回车！")
                        continue
                    return self._start_course(match, max_cycles)
                finally:
                    if session is not None:
                        self.auth.disconnect_session(session)
        except _Cancelled:
            self._print(f"已退出，{window}。")
            self._transition(RunnerState.INIT)
            return self.state
        except Exception as exc:
            return self._fail(str(exc))

    def _start_course(self, match: ChapterPageMatch, max_cycles: Optional[int]) -> RunnerState:
        url = match.page_url or match.page.url
        course_id = next(
            (value for key, value in parse_qsl(urlsplit(url).query) if key.lower() == "courseid"),
            url,
        )
        course = CourseInfo(course_id, match.page_title or "当前课程", url)
        self._checkpoint = load_checkpoint(self.config.state_file, url)
        completed = set(self.checkpoint.completed_unit_ids)
        total = len(match.units)
        done = sum(unit.completed or unit.unit_id in completed for unit in match.units)
        self._print(
            f"已扫描《{course.title}》章节目录：共 {total} 个课时，"
            f"已完成 {done} 个，未完成 {total - done} 个。"
        )
        if total > 0 and done == total:
            return self._complete(course)
        return self._monitor(match.page, max_cycles, course, match.units)

    def _complete(self, course: Optional[CourseInfo]) -> RunnerState:
        self._transition(RunnerState.COMPLETED)
        self._save()
        if course:
            self._print("本课程所有章节均已完成！")
            self.notifier.notify_info("课程全部完成", f"《{course.title}》已完成所有视频。")
        return self.state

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

    def _scan_chapters(self, page: Any) -> list[TaskUnit]:
        units = self.navigator.scan_units(page, set(self.checkpoint.completed_unit_ids))
        return [] if self._on_task_tab(page) else units

    def _catalog_error(self) -> RunnerState:
        window = "并保持 Edge 打开" if self.config.keep_browser_open else ""
        self._print(f"未能重新定位到课程「章节」目录（可能停留在任务/作业页），已安全停止{window}。")
        self._transition(RunnerState.ERROR)
        self._save()
        return self.state

    def _next_from_units(
        self, units: list[TaskUnit], reported: set[str],
    ) -> Optional[TaskUnit]:
        completed = set(self.checkpoint.completed_unit_ids)
        units = sorted(units, key=lambda unit: unit.order_key or (math.inf,))
        completed.update(unit.unit_id for unit in units if unit.completed)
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
        initial_units: Optional[list[TaskUnit]] = None,
    ) -> RunnerState:
        """Interactive courses use per-frame playback. Legacy page runs use one player."""
        config = self.config
        chosen_speed = config.target_speed
        speed_selected = False
        reported: set[str] = set()
        unit = None
        pending: Optional[AuthAlertEvent] = None
        cycles = 0
        catalog_ids = {item.unit_id for item in initial_units or []}
        while max_cycles is None or cycles < max_cycles:
            if unit is None:
                self._transition(RunnerState.SCANNING)
                if course is None:
                    if getattr(page, "url", None) != config.course_url:
                        self.navigator.open_course(page, config.course_url)
                    units = self._scan_chapters(page)
                    if not units:
                        return self._catalog_error()
                    unit = self.navigator.find_next_unit(units, set(self.checkpoint.completed_unit_ids))
                elif initial_units is not None:
                    unit = self._next_from_units(initial_units, reported)
                    initial_units = None
                else:
                    units = self._scan_chapters(page)
                    unit = self._next_from_units(units, reported) if units else None
                    # An exhausted sidebar may cover only the current chapter.
                    if unit is None and (not units or not catalog_ids.issubset(u.unit_id for u in units)):
                        if not course.url:
                            return self._catalog_error()
                        # Navigate to the saved URL and select Chapters even if the URL is unchanged.
                        opened = self.navigator.open_course_chapters(page, course)
                        if opened is not None and not isinstance(opened, bool):
                            page = opened
                        units = self._scan_chapters(page)
                        if not units:
                            return self._catalog_error()
                        catalog_ids = {item.unit_id for item in units}
                        unit = self._next_from_units(units, reported)
                if unit is None:
                    return self._complete(course)
                title = getattr(page, "title", "")
                course_title = course.title if course else (title() if callable(title) else title)
                if not self.navigator.navigate_to_unit(page, unit):
                    return self._fail(f"无法打开任务点 {unit.title}")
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
