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
    AuthAlertKind,
    AuthManagerProtocol,
    BrowserSession,
    ChapterPageMatch,
    CourseInfo,
    CourseNavigatorProtocol,
    GuardDetectorProtocol,
    NotifierProtocol,
    PlaybackStatus,
    PlayerControllerProtocol,
    PptCompletionResult,
    PptTask,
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
            if all(
                isinstance(ids, list) and all(isinstance(item, str) for item in ids)
                for ids in (checkpoint.completed_unit_ids, checkpoint.skipped_unit_ids)
            ):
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
        handled = self._handled_ids()
        skipped = set(self.checkpoint.skipped_unit_ids)
        total = len(match.units)
        done = sum(unit.completed or unit.unit_id in handled for unit in match.units)
        skipped_count = sum(unit.unit_id in skipped for unit in match.units)
        progress = f"已完成 {done - skipped_count} 个，"
        if skipped_count:
            progress += f"已跳过 {skipped_count} 个，"
        self._print(
            f"已扫描《{course.title}》章节目录：共 {total} 个课时，"
            f"{progress}未完成 {total - done} 个。"
        )
        if total > 0 and done == total:
            return self._complete(course, {unit.unit_id for unit in match.units})
        return self._monitor(match.page, max_cycles, course, match.units)

    def _complete(self, course: CourseInfo, catalog_ids: set[str]) -> RunnerState:
        self._transition(RunnerState.COMPLETED)
        self._save()
        completed = len(catalog_ids.intersection(self.checkpoint.completed_unit_ids))
        skipped = len(catalog_ids.intersection(self.checkpoint.skipped_unit_ids))
        summary = f"本课程全部处理完成：完成 {completed} 节视频/PPT，跳过 {skipped} 节答题/其他任务"
        if not skipped:
            self._print("本课程所有章节均已完成！")
        self._print(summary)
        self.notifier.notify_info("课程全部完成", f"《{course.title}》{summary}")
        return self.state

    def run_on_page(self, page: Any, *, max_cycles: Optional[int] = None) -> RunnerState:
        """Bound playback and human-verification polls together when testing."""
        try:
            self._select_checkpoint(self.config.course_url)
            self._transition(RunnerState.LOGIN_REQUIRED)
            if not self.auth.ensure_logged_in(page, self.config):
                return self._fail("登录失败或超时")
            self._transition(RunnerState.SCANNING)
            if getattr(page, "url", None) != self.config.course_url:
                self.navigator.open_course(page, self.config.course_url)
            title = getattr(page, "title", "")
            course = CourseInfo("", title() if callable(title) else title, self.config.course_url)
            units = self._scan_chapters(page)
            if not units:
                return self._catalog_error()
            return self._monitor(page, max_cycles, course, units, interactive=False)
        except Exception as exc:
            return self._fail(str(exc))

    def _handled_ids(self) -> set[str]:
        return set(self.checkpoint.completed_unit_ids) | set(self.checkpoint.skipped_unit_ids)

    def _scan_chapters(self, page: Any) -> list[TaskUnit]:
        try:
            units = self.navigator.scan_units(page, self._handled_ids())
            return [] if self._on_task_tab(page) else units
        except Exception as exc:
            self._print(f"读取章节目录失败：{exc}")
            return []

    def _restore_catalog(self, page: Any, course: CourseInfo) -> tuple[Any, list[TaskUnit]]:
        try:
            reopen = getattr(self.navigator, "open_course_chapters", None)
            if callable(reopen):
                opened = reopen(page, course)
                if opened is not None and not isinstance(opened, bool):
                    page = opened
            else:
                self.navigator.open_course(page, course.url)
            return page, self._scan_chapters(page)
        except Exception as exc:
            self._print(f"恢复章节目录失败：{exc}")
            return page, []

    def _navigate(self, page: Any, unit: TaskUnit) -> bool:
        context = getattr(page, "context", None)
        pages = getattr(context, "pages", [])
        before = list(pages) if isinstance(pages, (list, tuple)) else []
        try:
            return self.navigator.navigate_to_unit(page, unit)
        except Exception as exc:
            self._print(f"打开课时失败：{exc}")
            return False
        finally:
            # Keep the original study tab, without closing a user's new tab.
            pages = getattr(context, "pages", [])
            if before and page in pages and any(tab not in before for tab in pages):
                try:
                    page.bring_to_front()
                except Exception:
                    pass

    def _catalog_error(self) -> RunnerState:
        window = "并保持 Edge 打开" if self.config.keep_browser_open else ""
        self._print(f"未能重新定位到课程「章节」目录（可能停留在任务/作业页），已安全停止{window}。")
        self._transition(RunnerState.ERROR)
        self._save()
        return self.state

    def _next_from_units(
        self, units: list[TaskUnit], reported: set[str], deferred: set[str],
    ) -> Optional[TaskUnit]:
        handled = self._handled_ids()
        handled.update(unit.unit_id for unit in units if unit.completed)
        units = sorted(units, key=lambda unit: unit.order_key or (math.inf,))
        candidates = [unit for unit in units if unit.unit_id not in deferred]
        next_unit = self.navigator.find_next_unit(candidates, handled)
        # Older navigators filter out has_video=False, which can hide a PPT.
        skipped = []
        for unit in candidates:
            if unit.unit_id not in handled:
                if not unit.has_video or next_unit is None or next_unit.unit_id in handled:
                    next_unit = unit
                break
            if unit.unit_id not in reported and unit.unit_id not in self.checkpoint.skipped_unit_ids:
                skipped.append(unit.title)
                reported.add(unit.unit_id)
        else:
            next_unit = None
        if skipped:
            summary = "、".join(skipped[:3]) + ("等" if len(skipped) > 3 else "")
            self._print(f"跳过 {len(skipped)} 个已完成课时：{summary}")
        return next_unit

    def _finish_unit(
        self, unit: TaskUnit, reported: set[str], *, skip_reason: str = "",
    ) -> None:
        reported.add(unit.unit_id)
        self._checkpoint.last_unit_id = unit.unit_id
        if skip_reason:
            self._print(f"{skip_reason}：{unit.title}")
            ids = self.checkpoint.skipped_unit_ids
        else:
            ids = self.checkpoint.completed_unit_ids
        if unit.unit_id not in ids:
            ids.append(unit.unit_id)
        self._transition(RunnerState.NEXT_UNIT)
        self._save()

    def _next_task(self, page: Any, completed: set[str]) -> Optional[VideoTask]:
        locate = getattr(self.player, "locate_unfinished_video_frame", None)
        if callable(locate):
            task = locate(page, completed.copy())
            if task is not None and (task.completed or task.task_id in completed):
                if not callable(getattr(self.player, "list_video_tasks", None)):
                    return None
                # A stale frame can remain visible after the player fires "ended".
                return next((
                    video for video in self.player.list_video_tasks(page)
                    if not video.completed and video.task_id not in completed
                ), None)
            return task
        if completed:
            return None
        locate = getattr(self.player, "locate_video_frame", None)
        frame = locate(page) if callable(locate) else None
        return VideoTask("legacy", frame) if frame is not None else None

    def _next_ppt(self, page: Any, done: set[str]) -> Optional[PptTask]:
        locate = getattr(self.player, "locate_unfinished_ppt_task", None)
        if not callable(locate):
            return None
        task = locate(page, done.copy())
        if task is None or (not task.completed and task.task_id not in done):
            return task
        list_tasks = getattr(self.player, "list_ppt_tasks", None)
        if not callable(list_tasks):
            return None
        return next((
            ppt for ppt in list_tasks(page) if not ppt.completed and ppt.task_id not in done
        ), None)

    def _next_media(
        self, page: Any, videos: set[str], slides: set[str],
    ) -> tuple[Optional[VideoTask], Optional[PptTask]]:
        video = self._next_task(page, videos)
        if video is not None:
            return video, None
        return None, self._next_ppt(page, slides)

    def _scroll_ppt(self, page: Any, unit: TaskUnit, ppt: PptTask) -> bool:
        self._print(f"正在浏览 PPT：{unit.title}（自动滚动至底部）")
        try:
            result = self.player.complete_ppt_task(
                page, ppt, sleep_fn=lambda seconds: self._wait(page, seconds),
            )
        except Exception as exc:
            result = PptCompletionResult(False, error=str(exc))
        if not result.completed:
            self._print(f"PPT 未完成：{unit.title}（{result.error or '未到达底部'}）")
        return result.completed

    def _play(self, page: Any, task: Optional[VideoTask], speed: float) -> None:
        play_task = getattr(self.player, "ensure_video_task_playing", None)
        if task is not None and callable(play_task):
            play_task(page, task, target_speed=speed, muted=self.config.muted)
        else:
            self.player.ensure_playing_and_speed(page, target_speed=speed, muted=self.config.muted)

    def _rescan(
        self, page: Any, course: CourseInfo, catalog: dict[str, TaskUnit],
        deferred: set[str], after_skip: bool, navigation_failures: int,
    ) -> tuple[Any, list[TaskUnit]]:
        units = self._scan_chapters(page)
        excluded = self._handled_ids() | deferred
        if any(not u.completed and u.unit_id not in excluded for u in units):
            return page, units
        if units and catalog.keys() <= {u.unit_id for u in units}:
            return page, units

        # A sidebar can disappear or contain just the current chapter.
        for attempt in range(2 if after_skip else 1):
            if attempt:
                self._wait(page, 0.5)
            page, units = self._restore_catalog(page, course)
            if units:
                missing = catalog.keys() - {u.unit_id for u in units}
                if not any(key not in excluded and not catalog[key].completed for key in missing):
                    return page, units
                if any(not u.completed and u.unit_id not in excluded for u in units):
                    return page, units
        if after_skip and navigation_failures < 2:
            # Keep the last verified catalog across an isolated external link.
            return page, list(catalog.values())
        return page, []

    def _monitor(
        self, page: Any, max_cycles: Optional[int], course: CourseInfo,
        initial_units: list[TaskUnit], *, interactive: bool = True,
    ) -> RunnerState:
        config = self.config
        chosen_speed = config.target_speed
        speed_selected = not interactive
        legacy_page = not interactive and not any(
            callable(getattr(self.player, method, None)) for method in (
                "locate_unfinished_video_frame", "locate_video_frame", "locate_unfinished_ppt_task",
            )
        )
        reported: set[str] = set()
        deferred: set[str] = set()
        catalog: dict[str, TaskUnit] = {}
        unit = None
        pending: Optional[AuthAlertEvent] = None
        cycles = 0
        after_skip = False
        navigation_failures = 0
        while max_cycles is None or cycles < max_cycles:
            if unit is None:
                self._transition(RunnerState.SCANNING)
                if not catalog:
                    units = initial_units
                else:
                    page, units = self._rescan(
                        page, course, catalog, deferred, after_skip, navigation_failures,
                    )
                if not units:
                    return self._catalog_error()
                catalog.update((item.unit_id, item) for item in units)
                unit = self._next_from_units(units, reported, deferred)
                if unit is None:
                    if deferred:
                        state = self._fail(f"仍有 {len(deferred)} 节 PPT 未完成，请重试。")
                        self._save()
                        return state
                    return self._complete(course, set(catalog))
                if not self._navigate(page, unit):
                    self._finish_unit(
                        unit, reported, skip_reason="跳过无法按视频/PPT打开的课时（可能为答题/外链任务）",
                    )
                    navigation_failures += 1
                    after_skip = True
                    unit = None
                    cycles += 1
                    continue
                navigation_failures = 0
                self._checkpoint.last_unit_id = unit.unit_id
                self._transition(RunnerState.PLAYING)
                done_video_ids: set[str] = set()
                done_ppt_ids: set[str] = set()
                failed_ppt_ids: set[str] = set()
                did_any_supported_work = False
                empty_polls = 0
                task = None
                next_video = None
                ppt = None
                position = None
                last_progress = 0.0
                if legacy_page:
                    self._play(page, None, chosen_speed)

            cycles += 1
            if pending is None:
                pending = self.guard.detect_non_login_auth(
                    page,
                    is_initial_login_phase=False,
                    course_title=course.title,
                    unit_title=unit.title,
                )
                if (
                    (pending is None or pending.kind == AuthAlertKind.POPUP_QUIZ)
                    and not legacy_page and task is None and next_video is None and ppt is None
                ):
                    # A standalone chapter quiz has no player to resume.
                    next_video, ppt = self._next_media(page, done_video_ids, done_ppt_ids)
                    if next_video is None and ppt is None:
                        pending = None
                        empty_polls += 1
                        if empty_polls < 3:
                            self._wait(page, 0.5)
                        else:
                            self._finish_unit(
                                unit, reported, skip_reason="跳过非视频/PPT任务（需作答/其他形式）",
                            )
                            after_skip = True
                            unit = None
                        continue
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
                if task is not None or legacy_page:
                    self._play(page, task, chosen_speed)

                elif next_video is None and ppt is None:
                    # Verification blocked the initial media scan.
                    continue

            if next_video is not None:
                task, next_video = next_video, None
                if not speed_selected:
                    chosen_speed = self._choose_speed(page, task)
                    speed_selected = True
                self._play(page, task, chosen_speed)

            if ppt is not None:
                if self._scroll_ppt(page, unit, ppt):
                    done_ppt_ids.add(ppt.task_id)
                    did_any_supported_work = True
                else:
                    failed_ppt_ids.add(ppt.task_id)
            else:
                read_task = getattr(self.player, "read_video_task_status", None)
                if task is not None and callable(read_task):
                    status = read_task(page, task)
                else:
                    status = self.player.read_status(page)
                if not status.ended:
                    position, last_progress = self._maintain_playback(
                        page, task, status, chosen_speed, position, last_progress,
                    )
                    self._wait(page, config.poll_interval_sec)
                    continue
                if task is not None:
                    self._print(f"视频已完成：{unit.title} / {task.title or task.task_id}")
                    done_video_ids.add(task.task_id)
                did_any_supported_work = True
                task = None
                position = None

            if not legacy_page:
                next_video, ppt = self._next_media(
                    page, done_video_ids, done_ppt_ids | failed_ppt_ids,
                )
                if next_video is not None or ppt is not None:
                    continue
            after_skip = False
            if did_any_supported_work:
                self._finish_unit(unit, reported)
            else:
                # A failed viewer remains retryable on the next run.
                deferred.add(unit.unit_id)
            unit = None
        return self.state

    def _maintain_playback(
        self, page: Any, task: Optional[VideoTask], status: PlaybackStatus,
        chosen_speed: float, position: Optional[float], last_progress: float,
    ) -> tuple[float, float]:
        config = self.config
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
        return position, last_progress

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
