"""Exercise the state machine without a browser or real notifications."""

import json
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, create_autospec

import pytest

from xuexitong_helper import cli
from xuexitong_helper.contracts import (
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
    NotifyResult,
    PlaybackStatus,
    PlayerControllerProtocol,
    PptCompletionResult,
    PptTask,
    RunCheckpoint,
    RunnerState,
    TaskUnit,
    VideoTask,
)
from xuexitong_helper.runner import CourseRunner, load_checkpoint, save_checkpoint


PLAYING = PlaybackStatus(True, False, 5.0, 60.0, 2.0, True)
ENDED = replace(PLAYING, is_playing=False, ended=True, current_time=60.0)
FIRST = TaskUnit("一", "第一课")
SECOND = TaskUnit("二", "第二课")


@pytest.fixture
def page():
    return SimpleNamespace(url="about:blank", title=lambda: "课程名称")


@pytest.fixture
def base_runner(tmp_path):
    config = AppConfig(state_file=str(tmp_path / "progress.json"))
    auth = create_autospec(AuthManagerProtocol, instance=True)
    auth.ensure_logged_in.return_value = True
    nav = create_autospec(CourseNavigatorProtocol, instance=True)
    nav.is_on_task_tab.return_value = False
    nav.scan_units.return_value = [FIRST]
    nav.find_next_unit.side_effect = lambda units, ids: next(
        (unit for unit in units if unit.unit_id not in ids), None
    )
    nav.navigate_to_unit.return_value = True
    player = create_autospec(PlayerControllerProtocol, instance=True)
    player.ensure_playing_and_speed.return_value = PLAYING
    player.read_status.return_value = ENDED
    player.locate_unfinished_ppt_task.return_value = None
    guard = create_autospec(GuardDetectorProtocol, instance=True)
    guard.detect_non_login_auth.return_value = None
    notifier = create_autospec(NotifierProtocol, instance=True)
    notifier.notify_auth_required.return_value = NotifyResult(sent=True)
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    return CourseRunner(
        config, auth, nav, player, guard, notifier,
        sleep_fn=sleep, clock_fn=lambda: elapsed,
        input_fn=Mock(return_value="n"), print_fn=Mock(),
    )


@pytest.fixture
def runner(base_runner):
    # Exercise the original page-only player without task discovery APIs.
    del base_runner.player.locate_video_frame
    del base_runner.player.locate_unfinished_video_frame
    del base_runner.player.locate_unfinished_ppt_task
    return base_runner


def test_login_failure_is_silent(runner, page):
    runner.auth.ensure_logged_in.return_value = False
    assert runner.state is RunnerState.INIT
    assert runner.run_on_page(page) is RunnerState.ERROR
    runner.auth.ensure_logged_in.assert_called_once_with(page, runner.config)
    runner.guard.detect_non_login_auth.assert_not_called()
    runner.notifier.notify_auth_required.assert_not_called()
    runner.navigator.scan_units.assert_not_called()


@pytest.mark.parametrize("mode", ["default", "missing", "error", "injected"])
def test_monitor_wait_during_verification_and_playback(runner, page, monkeypatch, mode):
    sleep = Mock()
    monkeypatch.setattr("xuexitong_helper.runner.time.sleep", sleep)
    if mode != "missing":
        page.wait_for_timeout = Mock()
    if mode == "error":
        page.wait_for_timeout.side_effect = RuntimeError("closed")
    custom = Mock()
    options = {"sleep_fn": custom} if mode == "injected" else {}
    monitor = CourseRunner(
        runner.config, runner.auth, runner.navigator, runner.player, runner.guard, runner.notifier,
        **options,
    )
    runner.guard.detect_non_login_auth.side_effect = [
        AuthAlertEvent(AuthAlertKind.CAPTCHA, "验证", "请人工处理"), None
    ]
    runner.guard.is_auth_cleared.side_effect = [False, True]
    runner.player.read_status.side_effect = [PLAYING, ENDED]
    assert monitor.run_on_page(page, max_cycles=4) is RunnerState.COMPLETED
    delays = [runner.config.human_wait_poll_sec, runner.config.poll_interval_sec]
    expected = [call(seconds) for seconds in delays]
    assert sleep.call_args_list == (expected if mode in ("missing", "error") else [])
    assert custom.call_args_list == (expected if mode == "injected" else [])
    if mode == "injected":
        page.wait_for_timeout.assert_not_called()
    elif mode != "missing":
        assert page.wait_for_timeout.call_args_list == [call(seconds * 1000) for seconds in delays]


def test_auto_advance_persists_before_rescan(runner, page):
    progress = []

    def scan(page, ids):
        checkpoint = load_checkpoint(runner.config.state_file, runner.config.course_url)
        progress.append((ids, checkpoint.completed_unit_ids, checkpoint.last_state))
        return [FIRST, SECOND]

    runner.navigator.scan_units.side_effect = scan
    assert runner.run_on_page(page, max_cycles=5) is RunnerState.COMPLETED
    runner.auth.ensure_logged_in.assert_called_once_with(page, runner.config)
    runner.notifier.notify_auth_required.assert_not_called()
    assert runner.navigator.open_course.call_args_list[0] == call(page, runner.config.course_url)
    assert runner.navigator.navigate_to_unit.call_args_list == [call(page, FIRST), call(page, SECOND)]
    assert runner.player.ensure_playing_and_speed.call_args_list == [
        call(page, target_speed=2.0, muted=True)
    ] * 2
    assert progress == [
        (set(), [], "init"),
        ({"一"}, ["一"], "next_unit"),
        ({"一", "二"}, ["一", "二"], "next_unit"),
    ]
    saved = load_checkpoint(runner.config.state_file, runner.config.course_url)
    assert saved == runner.checkpoint
    assert saved.last_state == "completed" and saved.last_unit_id == "二"
    assert saved.updated_at


@pytest.mark.parametrize("kind", [AuthAlertKind.CAPTCHA, AuthAlertKind.FACE_VERIFY])
def test_wait_for_human_before_resuming(runner, page, kind):
    event = AuthAlertEvent(kind, "验证", "请人工处理")
    runner.guard.detect_non_login_auth.side_effect = [None, event, None]
    runner.guard.is_auth_cleared.side_effect = [False, False, True]
    runner.player.read_status.side_effect = [PLAYING, PLAYING, ENDED]
    runner.config.human_wait_poll_sec = 40
    history = []

    def play(*args, **kwargs):
        history.append(("play", runner.state))
        return PLAYING

    def alert(received):
        history.append(("alert", runner.state))
        return NotifyResult(sent=True)

    runner.player.ensure_playing_and_speed.side_effect = play
    runner.notifier.notify_auth_required.side_effect = alert
    assert runner.run_on_page(page, max_cycles=10) is RunnerState.COMPLETED
    assert history == [
        ("play", RunnerState.PLAYING),
        ("alert", RunnerState.WAITING_HUMAN),
        ("play", RunnerState.PLAYING),
    ]
    runner.guard.detect_non_login_auth.assert_called_with(
        page, is_initial_login_phase=False, course_title="课程名称", unit_title=FIRST.title
    )
    runner.notifier.notify_auth_required.assert_called_once_with(event)
    assert runner.guard.is_auth_cleared.call_args_list == [call(page, event)] * 3
    runner.player.ensure_playing_and_speed.assert_called_with(page, target_speed=2.0, muted=True)
    runner.player.recover_if_stalled.assert_not_called()


def test_wait_does_not_touch_player_or_repeat_alert(runner, page):
    event = AuthAlertEvent(AuthAlertKind.SESSION_EXPIRED, "掉线", "请重新登录")
    runner.guard.detect_non_login_auth.return_value = event
    runner.guard.is_auth_cleared.return_value = False
    assert runner.run_on_page(page, max_cycles=4) is RunnerState.WAITING_HUMAN
    runner.notifier.notify_auth_required.assert_called_once_with(event)
    runner.player.read_status.assert_not_called()
    runner.player.ensure_playing_and_speed.assert_called_once()
    runner.player.recover_if_stalled.assert_not_called()
    assert runner.checkpoint.completed_unit_ids == []


@pytest.mark.parametrize("change", [{"playback_rate": 1.0}, {"is_playing": False}, {"muted": False}])
def test_restore_playback_settings(runner, page, change):
    runner.player.read_status.side_effect = [replace(PLAYING, **change), ENDED]
    assert runner.run_on_page(page, max_cycles=4) is RunnerState.COMPLETED
    assert runner.player.ensure_playing_and_speed.call_args_list == [
        call(page, target_speed=2.0, muted=True)
    ] * 2


def test_stall_timer_resets_on_progress(runner, page):
    runner.config.stall_timeout_sec = 5.0
    runner.config.target_speed = 1.5
    runner.config.muted = False
    before = replace(PLAYING, playback_rate=1.5, muted=False)
    after = replace(before, current_time=6.0)
    runner.player.read_status.side_effect = [before, before, after, after, after, after, ENDED]
    assert runner.run_on_page(page, max_cycles=9) is RunnerState.COMPLETED
    runner.player.recover_if_stalled.assert_called_once_with(
        page, after, stall_seconds=6.0, stall_timeout_sec=5.0, target_speed=1.5, muted=False
    )


def test_resume_skips_completed_units(runner, page):
    runner.navigator.scan_units.return_value = [FIRST, SECOND]
    page.url = runner.config.course_url
    assert runner.run_on_page(page, max_cycles=1) is RunnerState.NEXT_UNIT
    resumed = CourseRunner(
        runner.config, runner.auth, runner.navigator, runner.player, runner.guard, runner.notifier
    )
    assert resumed.run_on_page(page, max_cycles=3) is RunnerState.COMPLETED
    runner.navigator.open_course.assert_not_called()
    assert runner.navigator.navigate_to_unit.call_args_list == [call(page, FIRST), call(page, SECOND)]
    assert resumed.checkpoint.completed_unit_ids == ["一", "二"]


def test_checkpoint_scope_and_failed_replace(tmp_path, monkeypatch):
    path = tmp_path / "subdir" / "progress.json"
    original = RunCheckpoint("course", ["一"])
    save_checkpoint(str(path), original)
    assert "一" in path.read_text(encoding="utf-8")
    assert load_checkpoint(path, "course") == original
    assert load_checkpoint(path, "other") == RunCheckpoint("other")
    monkeypatch.setattr(Path, "replace", Mock(side_effect=PermissionError))
    with pytest.raises(PermissionError):
        save_checkpoint(path, RunCheckpoint("course", ["二"]))
    assert load_checkpoint(path, "course") == original
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("existing", [True, False])
def test_browser_lifecycle(runner, page, existing):
    runner.config.keep_browser_open = runner.config.interactive = False
    context = runner.auth.launch_context.return_value
    context.pages = [page] if existing else []
    context.new_page.return_value = page
    playwright = object()
    assert runner.run(lambda: nullcontext(playwright)) is RunnerState.COMPLETED
    runner.auth.launch_context.assert_called_once_with(playwright, runner.config)
    assert context.new_page.call_count == int(not existing)
    runner.auth.ensure_logged_in.assert_called_once_with(page, runner.config)
    context.close.assert_called_once_with()


def test_interrupt_closes_browser(runner, page):
    runner.config.keep_browser_open = runner.config.interactive = False
    context = runner.auth.launch_context.return_value
    context.pages = [page]
    runner.player.read_status.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        runner.run(nullcontext)
    context.close.assert_called_once_with()


def test_navigation_failure_never_marks_unit_complete(runner, page):
    runner.navigator.navigate_to_unit.return_value = False
    assert runner.run_on_page(page, max_cycles=2) is RunnerState.COMPLETED
    assert runner.checkpoint.completed_unit_ids == []
    assert runner.checkpoint.skipped_unit_ids == ["一"]
    runner.player.ensure_playing_and_speed.assert_not_called()


def test_browser_failure_returns_error_and_closes_context(runner):
    runner.config.keep_browser_open = runner.config.interactive = False
    context = runner.auth.launch_context.return_value
    context.pages = []
    context.new_page.side_effect = RuntimeError("page closed")
    assert runner.run(nullcontext) is RunnerState.ERROR
    context.close.assert_called_once_with()


def test_cli_defaults_and_overrides():
    config, args = cli.parse_config([])
    assert config == AppConfig()
    assert config.interactive and config.keep_browser_open and config.preserve_user_speed
    assert args.speed is None and config.cdp_port is None and config.browser_executable is None
    assert config.target_speed == 2.0 and config.muted and not args.test_notify
    config, args = cli.parse_config([
        "--course-url", "course", "--speed", "0.5", "--unmute", "--profile-dir", "profile",
        "--browser", "chrome", "--state-file", "state", "--selectors-file", "selectors",
        "--poll-interval", "1", "--stall-timeout", "8", "--alert-cooldown", "0",
        "--no-toast", "--no-sound", "--test-notify",
    ])
    assert args.test_notify
    assert config == AppConfig(
        course_url="course", target_speed=0.5, muted=False, profile_dir="profile",
        browser_channel="chrome", state_file="state", selectors_file="selectors",
        poll_interval_sec=1, stall_timeout_sec=8, alert_cooldown_sec=0,
        enable_desktop_toast=False, enable_sound_alert=False, preserve_user_speed=False,
    )


def test_cli_interactive_options():
    config, _ = cli.parse_config([
        "--speed", "1.5", "--non-interactive", "--close-on-exit",
        "--cdp-port", "9223", "--browser-path", "Edge Path/msedge.exe",
    ])
    assert config.target_speed == 1.5 and not config.preserve_user_speed
    assert not config.interactive and not config.keep_browser_open
    assert config.cdp_port == 9223 and config.browser_executable == "Edge Path/msedge.exe"


@pytest.mark.parametrize("speed", ["0.49", "2.01", "nan", "inf", "bad"])
def test_invalid_speed(speed):
    with pytest.raises(SystemExit) as exc:
        cli.parse_config(["--speed", speed])
    assert exc.value.code == 2


@pytest.fixture
def notifier_factory(monkeypatch):
    factory = Mock()
    module = SimpleNamespace(WindowsNotifier=factory)
    monkeypatch.setitem(sys.modules, "xuexitong_helper.notifier", module)
    return factory


@pytest.mark.parametrize("sent", [True, False])
def test_notification_only(monkeypatch, notifier_factory, sent):
    monkeypatch.setitem(sys.modules, "xuexitong_helper.auth_profile", None)
    runner_factory = Mock()
    monkeypatch.setattr(cli, "CourseRunner", runner_factory)
    notify = notifier_factory.return_value.notify_auth_required
    notify.return_value = NotifyResult(sent=sent)
    args = ["--test-notify", "--no-sound", "--alert-cooldown", "12"]
    assert cli.main(args) == (0 if sent else 1)
    notifier_factory.assert_called_once_with(
        enable_desktop_toast=True, enable_sound_alert=False, cooldown_sec=12.0
    )
    notify.assert_called_once()
    assert isinstance(notify.call_args.args[0], AuthAlertEvent)
    runner_factory.assert_not_called()


@pytest.mark.parametrize(
    "outcome,code",
    [(RunnerState.COMPLETED, 0), (RunnerState.INIT, 0),
     (RunnerState.ERROR, 1), (KeyboardInterrupt, 130)],
)
def test_cli_wiring(monkeypatch, tmp_path, notifier_factory, outcome, code, capsys):
    factories = []
    for module, name in [
        ("auth_profile", "AuthManager"), ("course_navigator", "CourseNavigator"),
        ("guard_detector", "GuardDetector"), ("player_controller", "PlayerController"),
    ]:
        factory = Mock()
        factories.append(factory)
        stub = SimpleNamespace(**{name: factory})
        monkeypatch.setitem(sys.modules, f"xuexitong_helper.{module}", stub)
    selectors = tmp_path / "selectors.json"
    selectors.write_text(json.dumps({"captcha_selectors": ["#custom"]}), encoding="utf-8")
    run = Mock(side_effect=[outcome])
    monkeypatch.setattr(cli.CourseRunner, "run", run)
    assert cli.main(["--selectors-file", str(selectors)]) == code
    if outcome is KeyboardInterrupt:
        assert "已停止脚本，Edge 窗口保持打开。" in capsys.readouterr().out
    run.assert_called_once_with()
    for factory in factories:
        assert factory.call_args.kwargs["selectors"].captcha_selectors == ["#custom"]


COURSE = CourseInfo("42", "数学", "https://example.org/mooc2-ans/mycourse/stu?courseId=42")
PROMPT = "请在 Edge 中进入目标课程的「章节」页面，准备好后按回车开始扫描（输入 n 退出）："
VIDEO = VideoTask("v1", "frame1", title="视频一")
OTHER = VideoTask("v2", "frame2", title="视频二")


@pytest.fixture
def interactive(base_runner, page):
    runner = base_runner
    session = BrowserSession(context=Mock(pages=[page]), detached=True)
    runner.auth.start_detached_browser.return_value = session
    runner.auth.attach_detached_session.return_value = session
    page.url = COURSE.url
    runner.navigator.find_chapter_page.return_value = ChapterPageMatch(
        True, page, COURSE.url, COURSE.title, [FIRST]
    )

    def open_chapters(active, course):
        active.url = course.url
        return active

    def navigate(active, unit):
        active.url = "https://example.org/studentstudy/" + unit.unit_id
        return True

    runner.navigator.open_course_chapters.side_effect = open_chapters
    runner.navigator.navigate_to_unit.side_effect = navigate
    runner.player.get_available_speeds.return_value = [1.0, 1.25, 1.5]
    runner.player.locate_unfinished_video_frame.side_effect = (
        lambda page, ids: None if VIDEO.task_id in ids else VIDEO
    )
    runner.player.read_video_task_status.return_value = ENDED
    return runner


def output(runner):
    return "\n".join(item.args[0] for item in runner._print.call_args_list)


@pytest.mark.parametrize("answer", ["n", " NO ", EOFError, KeyboardInterrupt])
def test_native_cancel_never_attaches(runner, answer):
    runner._input.side_effect = ["?", answer]
    assert runner.run(nullcontext) is RunnerState.INIT
    runner.auth.start_detached_browser.assert_called_once_with(runner.config)
    runner.auth.attach_detached_session.assert_not_called()
    runner.auth.disconnect_session.assert_not_called()
    runner.auth.launch_detached_session.assert_not_called()
    runner.navigator.list_courses.assert_not_called()
    assert "Edge 窗口保持打开" in output(runner)


@pytest.mark.parametrize("miss,reason", [
    (ChapterPageMatch(False, on_task_tab=True, reason="仅找到我的学习任务"), "仅找到我的学习任务"),
    (ChapterPageMatch(True, reason="目录尚未加载"), "目录尚未加载"),
    (RuntimeError("tab closed"), "tab closed"),
])
def test_rescan_detaches_and_reuses_browser(interactive, page, miss, reason):
    runner = interactive
    session = runner.auth.start_detached_browser.return_value
    second = BrowserSession(context=Mock(pages=[page, object()]), detached=True)
    runner.auth.attach_detached_session.side_effect = [session, second]
    find = runner.navigator.find_chapter_page
    find.side_effect = [miss, find.return_value]
    runner._input.side_effect = ["", "", ""]
    events = Mock()
    events.attach_mock(runner.auth.start_detached_browser, "start")
    events.attach_mock(runner._input, "prompt")
    events.attach_mock(runner.auth.attach_detached_session, "attach")
    events.attach_mock(find, "scan")
    events.attach_mock(runner.auth.disconnect_session, "disconnect")
    events.attach_mock(runner.player.ensure_video_task_playing, "play")
    events.attach_mock(runner.notifier.notify_info, "notify")
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert events.method_calls == [
        call.start(runner.config), call.prompt(PROMPT), call.attach(None, session),
        call.scan(session.context), call.disconnect(session), call.prompt(PROMPT),
        call.attach(None, session), call.scan(second.context), call.prompt(ANY),
        call.play(page, VIDEO, target_speed=1.5, muted=True),
        call.notify("课程全部完成", ANY), call.disconnect(second),
    ]
    log = output(runner)
    assert log.index(reason) < log.index("已扫描《数学》")
    if isinstance(miss, ChapterPageMatch) and miss.on_task_tab:
        assert "当前在「任务/作业」页，请切换到左侧「章节」页再按回车" in log
    runner.navigator.list_courses.assert_not_called()
    runner.navigator.open_course_chapters.assert_not_called()
    runner.navigator.navigate_to_unit.assert_called_once_with(page, FIRST)
    assert runner.checkpoint.course_url == COURSE.url
    session.context.close.assert_not_called()
    second.context.close.assert_not_called()


@pytest.mark.parametrize("found,on_task,units", [
    (False, True, []), (True, False, []), (False, False, [FIRST]), (True, True, [FIRST]),
])
def test_unverified_catalog_never_completes(interactive, page, found, on_task, units):
    runner = interactive
    runner.navigator.find_chapter_page.return_value = ChapterPageMatch(
        found, page, COURSE.url, COURSE.title, units, on_task, "目录不可用"
    )
    runner._input.side_effect = ["y", "n"]
    assert runner.run(nullcontext) is RunnerState.INIT
    assert "目录不可用" in output(runner) and "已完成" not in output(runner)
    runner.auth.disconnect_session.assert_called_once()
    runner.navigator.navigate_to_unit.assert_not_called()
    runner.notifier.notify_info.assert_not_called()
    assert not Path(runner.config.state_file).exists()


@pytest.mark.parametrize("has_tab_check", [True, False])
def test_legacy_navigator_scans_tabs_in_reverse(interactive, page, has_tab_check):
    runner = interactive
    del runner.navigator.find_chapter_page
    context = runner.auth.start_detached_browser.return_value.context
    other = SimpleNamespace(url="https://example.org/other")
    context.pages = [page, other]
    if has_tab_check:
        runner.navigator.is_on_task_tab.side_effect = lambda active: active is other
    else:
        del runner.navigator.is_on_task_tab
        runner.navigator.scan_units.side_effect = [[], [FIRST], [FIRST]]
    runner._input.side_effect = ["r", ""]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert runner.navigator.scan_units.call_args_list == (
        ([] if has_tab_check else [call(other, set())]) + [call(page, set()), call(page, {"一"})]
    )
    runner.navigator.navigate_to_unit.assert_called_once_with(page, FIRST)
    assert runner.checkpoint.course_url == COURSE.url


def test_all_done_merges_checkpoint_before_counting(interactive):
    runner = interactive
    save_checkpoint(runner.config.state_file, RunCheckpoint(COURSE.url, ["一", "旧课时"]))
    runner.navigator.find_chapter_page.return_value.units = [FIRST, replace(SECOND, completed=True)]
    runner._input.side_effect = ["r"]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert "已扫描《数学》章节目录：共 2 个课时，已完成 2 个，未完成 0 个。" in output(runner)
    assert "本课程所有章节均已完成！" in output(runner)
    runner.navigator.scan_units.assert_not_called()
    runner.navigator.navigate_to_unit.assert_not_called()
    runner.player.get_available_speeds.assert_not_called()
    assert load_checkpoint(runner.config.state_file, COURSE.url).last_state == "completed"


@pytest.mark.parametrize("answer", ["n", "no", EOFError, KeyboardInterrupt])
def test_cancel_speed_keeps_edge_open(interactive, answer):
    runner = interactive
    runner._input.side_effect = ["", answer]
    assert runner.run(nullcontext) is RunnerState.INIT
    session = runner.auth.start_detached_browser.return_value
    runner.auth.disconnect_session.assert_called_once_with(session)
    session.context.close.assert_not_called()
    runner.player.get_available_speeds.assert_called_once()
    runner.player.ensure_video_task_playing.assert_not_called()
    runner.notifier.notify_info.assert_not_called()
    assert not Path(runner.config.state_file).exists()


@pytest.mark.parametrize("speeds,answer,expected", [
    ([1.0, 1.25, 1.5], "", 1.5), ([1.0, 1.25, 1.5], "2", 1.25),
    ([1.0, 1.5, 2.0], "1.5", 1.5), ([1.0, 1.5, 2.0], "2", 2.0),
    ([1.0, 1.5, 2.0], "#2", 1.5), ([2.0, 1.5, 1.0], "", 2.0),
])
def test_select_available_speed(interactive, page, speeds, answer, expected):
    runner = interactive
    runner._input.side_effect = ["", "invalid", "1.7", answer]
    runner.player.get_available_speeds.return_value = speeds
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    runner.player.get_available_speeds.assert_called_once_with(page, VIDEO.frame)
    for index, rate in enumerate(sorted(speeds), 1):
        assert f"[{index}] {rate:g}x" in output(runner)
    runner.player.ensure_video_task_playing.assert_called_once_with(
        page, VIDEO, target_speed=expected, muted=True
    )


@pytest.mark.parametrize("target,expected", [(1.25, 1.25), (2.0, 1.5)])
def test_explicit_speed_skips_prompt(interactive, page, target, expected):
    runner = interactive
    runner.config.preserve_user_speed = False
    runner.config.target_speed = target
    runner.config.muted = False
    runner._input.side_effect = [""]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    runner.player.ensure_video_task_playing.assert_called_once_with(
        page, VIDEO, target_speed=expected, muted=False
    )
    if target != expected:
        assert "超过可用上限" in output(runner)


def test_continuous_natural_order_skips_and_multiple_tasks(interactive, page):
    runner = interactive
    runner._input.side_effect = ["", "2"]
    save_checkpoint(runner.config.state_file, RunCheckpoint(COURSE.url, ["1"]))
    units = [
        TaskUnit(str(i), f"1.{i}", completed=i == 3, has_video=i != 6, order_key=(1, i))
        for i in (10, 3, 4, 2, 1, 6)
    ]
    runner.navigator.find_chapter_page.return_value.units = units
    runner.navigator.scan_units.return_value = units
    events = []

    def locate(active, ids):
        tasks = {"2": [VIDEO, OTHER], "4": [], "6": [], "10": [VIDEO]}
        return next((task for task in tasks[runner.checkpoint.last_unit_id]
                     if task.task_id not in ids), None)

    def play(active, task, *, target_speed, muted):
        assert target_speed == 1.25 and muted
        persisted = load_checkpoint(runner.config.state_file, COURSE.url)
        events.append((active.url.split("/")[-1], task.task_id, persisted.completed_unit_ids))
        return PLAYING

    runner.player.locate_unfinished_video_frame.side_effect = locate
    runner.player.ensure_video_task_playing.side_effect = play
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert [c.args[1].title for c in runner.navigator.navigate_to_unit.call_args_list] == [
        "1.2", "1.4", "1.6", "1.10",
    ]
    assert events == [("2", "v1", ["1"]), ("2", "v2", ["1"]), ("10", "v1", ["1", "2"])]
    assert runner.player.locate_unfinished_video_frame.call_args_list == [
        call(page, set()), call(page, {"v1"}), call(page, {"v1", "v2"}),
        *[call(page, set())] * 6, call(page, set()), call(page, {"v1"}),
    ]
    runner.player.get_available_speeds.assert_called_once_with(page, VIDEO.frame)
    assert runner.checkpoint.completed_unit_ids == ["1", "2", "10"]
    assert runner.checkpoint.skipped_unit_ids == ["4", "6"]
    assert runner.checkpoint.last_state == "completed"
    log = output(runner)
    assert "已扫描《数学》章节目录：共 6 个课时，已完成 2 个，未完成 4 个。" in log
    assert "跳过非视频/PPT任务（需作答/其他形式）：1.6" in log
    assert log.index("已完成课时：1.1") < log.index("视频二") < log.index("已完成课时：1.3")
    assert "跳过非视频/PPT任务（需作答/其他形式）：1.4" in log
    runner.notifier.notify_info.assert_called_once_with("课程全部完成", ANY)


@pytest.mark.parametrize("sidebar", [[], [FIRST], [replace(SECOND, completed=True)]])
def test_catalog_fallback_rescans_and_uses_new_page(interactive, page, sidebar):
    runner = interactive
    runner._input.side_effect = ["", ""]
    runner.navigator.find_chapter_page.return_value.units = [FIRST, SECOND]
    other_page = SimpleNamespace(url=COURSE.url, on_task=True)

    def reopen(active, course):
        assert active is page and course == COURSE
        # Loading the same top-level URL defaults to Tasks. Selecting Chapters changes only the tab.
        other_page.on_task = False
        return other_page

    runner.navigator.open_course_chapters.side_effect = reopen
    runner.navigator.is_on_task_tab.side_effect = lambda active: getattr(active, "on_task", False)
    runner.navigator.scan_units.side_effect = [sidebar, [FIRST, SECOND], [FIRST, SECOND]]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    runner.navigator.open_course_chapters.assert_called_once_with(page, COURSE)
    assert runner.navigator.scan_units.call_args_list == [
        call(page, {"一"}), call(other_page, {"一"}), call(other_page, {"一", "二"}),
    ]
    assert runner.navigator.navigate_to_unit.call_args_list == [
        call(page, FIRST), call(other_page, SECOND),
    ]
    assert runner.checkpoint.completed_unit_ids == ["一", "二"]


@pytest.mark.parametrize("units,on_task", [
    ([], False), ([], True), ([replace(FIRST, completed=True)], True), ([SECOND], True),
])
def test_inconclusive_recheck_stops_and_saves_progress(interactive, page, units, on_task):
    runner = interactive
    runner._input.side_effect = ["", ""]
    runner.navigator.find_chapter_page.return_value.units = [FIRST, SECOND]
    runner.navigator.scan_units.side_effect = [[], units]
    runner.navigator.is_on_task_tab.side_effect = lambda active: on_task and active.url == COURSE.url
    assert runner.run(nullcontext) is RunnerState.ERROR
    runner.navigator.open_course_chapters.assert_called_once_with(page, COURSE)
    runner.navigator.navigate_to_unit.assert_called_once_with(page, FIRST)
    runner.notifier.notify_info.assert_not_called()
    runner.auth.disconnect_session.assert_called_once()
    saved = load_checkpoint(runner.config.state_file, COURSE.url)
    assert saved.last_state == "error" and saved.completed_unit_ids == ["一"]
    assert "未能重新定位到课程「章节」目录" in output(runner)
    assert "本课程所有章节均已完成" not in output(runner)


def test_noninteractive_empty_scan_never_completes(runner, page):
    runner.navigator.scan_units.return_value = []
    assert runner.run_on_page(page) is RunnerState.ERROR
    runner.notifier.notify_info.assert_not_called()


@pytest.mark.parametrize("kind", list(AuthAlertKind))
def test_interactive_resumes_after_human_verification(interactive, page, kind):
    runner = interactive
    runner._input.side_effect = ["", "1.25"]
    runner.navigator.find_chapter_page.return_value.units = [FIRST, SECOND]
    runner.navigator.scan_units.return_value = [FIRST, SECOND]
    event = AuthAlertEvent(kind, "验证", "请人工处理")
    runner.guard.detect_non_login_auth.side_effect = [None, event, None]
    runner.guard.is_auth_cleared.side_effect = [False, True]
    runner.player.read_video_task_status.side_effect = [
        replace(PLAYING, playback_rate=1.25), ENDED, ENDED,
    ]
    runner._sleep = None
    page.wait_for_timeout = Mock()
    states = []
    runner._log = states.append
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert states[states.index("waiting_human") + 1] == "playing"
    runner.notifier.notify_auth_required.assert_called_once_with(event)
    assert runner.guard.detect_non_login_auth.call_args_list[1] == call(
        page, is_initial_login_phase=False, course_title=COURSE.title, unit_title=FIRST.title
    )
    assert runner.guard.is_auth_cleared.call_args_list == [call(page, event)] * 2
    assert page.wait_for_timeout.call_args_list == [call(3000), call(2000)]
    assert runner.player.ensure_video_task_playing.call_args_list == [
        call(page, VIDEO, target_speed=1.25, muted=True)
    ] * 3
    assert runner.checkpoint.completed_unit_ids == ["一", "二"]


def test_blocked_unit_is_not_skipped(interactive):
    runner = interactive
    runner._input.side_effect = [""]
    runner.guard.detect_non_login_auth.return_value = AuthAlertEvent(
        AuthAlertKind.SESSION_EXPIRED, "掉线", "重新登录"
    )
    runner.guard.is_auth_cleared.return_value = False
    context = runner.auth.start_detached_browser.return_value.context
    assert runner.run_interactive(context, max_cycles=2) is RunnerState.WAITING_HUMAN
    runner.notifier.notify_auth_required.assert_called_once()
    runner.player.locate_unfinished_video_frame.assert_not_called()
    runner.player.read_video_task_status.assert_not_called()
    assert runner.checkpoint.completed_unit_ids == []


def test_interactive_restores_speed_pause_and_stall_on_correct_task(interactive, page):
    runner = interactive
    runner.config.stall_timeout_sec = 6
    runner._input.side_effect = ["", ""]
    normal = replace(PLAYING, playback_rate=1.5)
    runner.player.read_video_task_status.side_effect = [
        replace(normal, is_playing=False), replace(normal, playback_rate=1), normal, ENDED,
    ]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert runner.player.ensure_video_task_playing.call_args_list == [
        call(page, VIDEO, target_speed=1.5, muted=True)
    ] * 4
    runner.player.recover_if_stalled.assert_not_called()


def test_legacy_player_skips_empty_first_unit_then_plays(interactive, page):
    runner = interactive
    runner._input.side_effect = ["", ""]
    runner.navigator.find_chapter_page.return_value.units = [FIRST, SECOND]
    runner.navigator.scan_units.return_value = [FIRST, SECOND]
    del runner.player.locate_unfinished_video_frame
    del runner.player.ensure_video_task_playing
    del runner.player.read_video_task_status
    del runner.player.locate_unfinished_ppt_task
    runner.player.locate_video_frame.side_effect = [None, None, None, VIDEO.frame]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert runner.checkpoint.completed_unit_ids == ["二"]
    assert runner.checkpoint.skipped_unit_ids == ["一"]
    runner.player.get_available_speeds.assert_called_once_with(page, VIDEO.frame)
    runner.player.ensure_playing_and_speed.assert_called_once_with(page, target_speed=1.5, muted=True)


def test_all_skipped_never_prompts_for_speed(interactive):
    runner = interactive
    runner.navigator.find_chapter_page.return_value.units = [
        replace(FIRST, completed=True), replace(SECOND, has_video=False),
    ]
    runner.navigator.scan_units.return_value = runner.navigator.find_chapter_page.return_value.units
    runner.player.locate_unfinished_video_frame.side_effect = None
    runner.player.locate_unfinished_video_frame.return_value = None
    runner._input.side_effect = [""]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    runner.navigator.navigate_to_unit.assert_called_once_with(ANY, replace(SECOND, has_video=False))
    runner.player.get_available_speeds.assert_not_called()
    saved = load_checkpoint(runner.config.state_file, COURSE.url)
    assert saved.completed_unit_ids == [] and saved.skipped_unit_ids == ["二"]
    assert "跳过非视频/PPT任务（需作答/其他形式）：第二课" in output(runner)


def test_stale_frame_does_not_replay_finished_tasks(interactive, page):
    runner = interactive
    runner.player.locate_unfinished_video_frame.side_effect = None
    runner.player.locate_unfinished_video_frame.return_value = VIDEO
    runner.player.list_video_tasks.return_value = [VIDEO, replace(OTHER, completed=True)]
    runner._input.side_effect = ["", ""]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    runner.player.ensure_video_task_playing.assert_called_once_with(
        page, VIDEO, target_speed=1.5, muted=True
    )


def test_native_disconnect_on_monitor_interrupt(interactive):
    runner = interactive
    runner._input.side_effect = ["", ""]
    runner.player.read_video_task_status.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        runner.run(nullcontext)
    session = runner.auth.start_detached_browser.return_value
    runner.auth.disconnect_session.assert_called_once_with(session)
    session.context.close.assert_not_called()
    assert runner.checkpoint.completed_unit_ids == []


@pytest.mark.parametrize("interactive", [True, False])
def test_detached_disconnect_preserves_window(runner, page, interactive):
    runner.config.interactive = interactive
    if interactive:
        del runner.auth.attach_detached_session
    page.url = runner.config.course_url
    context = Mock(pages=[page])
    session = BrowserSession(context=context, detached=True)
    runner.auth.launch_detached_session.return_value = session
    playwright = object()
    outcome = runner.run(lambda: nullcontext(playwright))
    assert outcome is (RunnerState.INIT if interactive else RunnerState.COMPLETED)
    runner.auth.launch_detached_session.assert_called_once_with(playwright, runner.config)
    runner.auth.launch_context.assert_not_called()
    runner.auth.disconnect_session.assert_called_once_with(session)
    context.close.assert_not_called()


def test_detached_disconnect_on_interrupt(runner):
    del runner.auth.start_detached_browser
    session = BrowserSession(context=Mock(), detached=True)
    runner.auth.launch_detached_session.return_value = session
    runner.run_interactive = Mock(side_effect=KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        runner.run(nullcontext)
    runner.run_interactive.assert_called_once_with(session.context)
    runner.auth.disconnect_session.assert_called_once_with(session)
    session.context.close.assert_not_called()


def test_interactive_close_on_exit(runner):
    runner.config.keep_browser_open = False
    context = runner.auth.launch_context.return_value
    context.pages = []
    assert runner.run(nullcontext) is RunnerState.INIT
    runner.navigator.open_course.assert_called_once_with(context.new_page.return_value, runner.config.course_url)
    context.close.assert_called_once_with()
    runner.auth.launch_detached_session.assert_not_called()


def test_legacy_auth_uses_original_context_lifecycle(runner, page):
    del runner.auth.start_detached_browser
    del runner.auth.attach_detached_session
    del runner.auth.launch_detached_session
    context = runner.auth.launch_context.return_value
    context.pages = [page]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    runner.auth.ensure_logged_in.assert_called_once_with(page, runner.config)
    context.close.assert_called_once_with()


def test_one_click_launcher():
    data = (Path(__file__).resolve().parents[1] / "一键启动学习通助手.bat").read_bytes()
    assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")
    script = data.decode("utf-8")
    assert "chcp 65001" in script
    assert r'"%~dp0.venv\Scripts\python.exe" -m xuexitong_helper %*' in script


PPT = PptTask("v1", "doc-frame")
PPT_TWO = PptTask("p2", "second-doc-frame")
BOTTOM = PptCompletionResult(completed=True, scrolled_to_bottom=True)


def configure_tasks(runner, units, videos, slides):
    runner.navigator.find_chapter_page.return_value.units = units
    runner.navigator.scan_units.return_value = units

    def locate(tasks, ids):
        return next((
            item for item in tasks.get(runner.checkpoint.last_unit_id, [])
            if item.task_id not in ids and not item.completed
        ), None)

    runner.player.locate_unfinished_video_frame.side_effect = lambda page, ids: locate(videos, ids)
    runner.player.locate_unfinished_ppt_task.side_effect = lambda page, ids: locate(slides, ids)
    runner.player.complete_ppt_task.return_value = BOTTOM


def test_mixed_course_delays_speed_and_persists_skips(interactive, page):
    runner = interactive
    units = [
        TaskUnit(str(i), f"1.{i}", has_video=i != 1, order_key=(1, i))
        for i in range(1, 6)
    ]
    configure_tasks(runner, units, {"3": [VIDEO, OTHER], "5": [VIDEO]},
                    {"1": [PPT], "3": [PPT, PPT_TWO]})
    # Legacy navigators may wrongly exclude PPT chapters.
    runner.navigator.find_next_unit.side_effect = lambda items, ids: next(
        (u for u in items if u.has_video and u.unit_id not in ids), None
    )
    events = []

    def navigate(active, unit):
        assert active is page
        events.append(("open", unit.unit_id))
        if unit.unit_id in ("3", "5"):
            saved = load_checkpoint(runner.config.state_file, COURSE.url)
            assert saved.completed_unit_ids == (["1"] if unit.unit_id == "3" else ["1", "3"])
            assert saved.skipped_unit_ids == (["2"] if unit.unit_id == "3" else ["2", "4"])
        return unit.unit_id != "4"

    def scroll(active, task, *, sleep_fn):
        assert active is page
        sleep_fn(0.01)
        events.append(("ppt", task.task_id))
        return BOTTOM

    def answer(prompt):
        if prompt == PROMPT:
            return ""
        events.append(("speed", runner.checkpoint.last_unit_id))
        return "1.25"

    runner._input.side_effect = answer
    runner.navigator.navigate_to_unit.side_effect = navigate
    runner.player.complete_ppt_task.side_effect = scroll
    runner.player.ensure_video_task_playing.side_effect = (
        lambda active, task, **kw: events.append((task.task_id, kw["target_speed"]))
    )
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert events == [
        ("open", "1"), ("ppt", "v1"), ("open", "2"), ("open", "3"),
        ("speed", "3"), ("v1", 1.25), ("v2", 1.25), ("ppt", "v1"), ("ppt", "p2"),
        ("open", "4"), ("open", "5"), ("v1", 1.25),
    ]
    runner.player.get_available_speeds.assert_called_once_with(page, VIDEO.frame)
    saved = load_checkpoint(runner.config.state_file, COURSE.url)
    assert saved.completed_unit_ids == ["1", "3", "5"]
    assert saved.skipped_unit_ids == ["2", "4"]
    assert saved.last_state == "completed"
    runner.navigator.scan_units.assert_called_with(page, {"1", "2", "3", "4", "5"})
    summary = "本课程全部处理完成：完成 3 节视频/PPT，跳过 2 节答题/其他任务"
    log = output(runner)
    assert "跳过非视频/PPT任务（需作答/其他形式）：1.2" in log
    assert "跳过无法按视频/PPT打开的课时（可能为答题/外链任务）：1.4" in log
    assert "正在浏览 PPT：1.1（自动滚动至底部）" in log and summary in log
    runner.notifier.notify_info.assert_called_once_with("课程全部完成", f"《数学》{summary}")
    runner.auth.start_detached_browser.return_value.context.close.assert_not_called()


@pytest.mark.parametrize("interactive_mode", [True, False])
def test_ppt_only_no_speed_or_video(interactive, page, interactive_mode):
    runner = interactive
    configure_tasks(runner, [FIRST, SECOND], {}, {"一": [PPT, PPT_TWO], "二": [PPT]})
    runner._input.side_effect = [""]
    if interactive_mode:
        assert runner.run(nullcontext) is RunnerState.COMPLETED
        runner._input.assert_called_once_with(PROMPT)
    else:
        runner.config.course_url = COURSE.url
        assert runner.run_on_page(page) is RunnerState.COMPLETED
        runner._input.assert_not_called()
    assert runner.checkpoint.completed_unit_ids == ["一", "二"]
    assert runner.checkpoint.skipped_unit_ids == []
    assert runner.player.complete_ppt_task.call_args_list == [
        call(page, ppt, sleep_fn=ANY) for ppt in (PPT, PPT_TWO, PPT)
    ]
    runner.player.get_available_speeds.assert_not_called()
    runner.player.ensure_video_task_playing.assert_not_called()
    runner.player.ensure_playing_and_speed.assert_not_called()


def test_ppt_auth_waits_before_scrolling_next_document(interactive, page):
    runner = interactive
    configure_tasks(runner, [FIRST], {}, {"一": [PPT, PPT_TWO]})
    runner._input.side_effect = [""]
    event = AuthAlertEvent(AuthAlertKind.FACE_VERIFY, "验证", "请人工处理")
    runner.guard.detect_non_login_auth.side_effect = [None, event, None]
    runner.guard.is_auth_cleared.side_effect = [False, True]
    events = Mock()
    events.attach_mock(runner.player.complete_ppt_task, "scroll")
    events.attach_mock(runner.notifier.notify_auth_required, "notify")
    events.attach_mock(runner.guard.is_auth_cleared, "clear")
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert events.method_calls == [
        call.scroll(page, PPT, sleep_fn=ANY), call.notify(event),
        call.clear(page, event), call.clear(page, event), call.scroll(page, PPT_TWO, sleep_fn=ANY),
    ]
    runner.guard.detect_non_login_auth.assert_called_with(
        page, is_initial_login_phase=False, course_title=COURSE.title, unit_title=FIRST.title,
    )


@pytest.mark.parametrize("kind", ["video", "ppt"])
def test_task_appears_on_third_poll(interactive, kind):
    runner = interactive
    configure_tasks(runner, [FIRST], {}, {})
    runner._input.side_effect = ["", ""]
    runner._sleep = Mock()
    if kind == "video":
        runner.player.locate_unfinished_video_frame.side_effect = [None, None, VIDEO, None]
    else:
        runner.player.locate_unfinished_ppt_task.side_effect = [None, None, PPT, None]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert runner._sleep.call_args_list == [call(0.5), call(0.5)]
    assert runner.checkpoint.completed_unit_ids == ["一"]
    assert runner.checkpoint.skipped_unit_ids == []


def test_legacy_checkpoint_and_invalid_skipped_ids(tmp_path):
    path = tmp_path / "checkpoint.json"
    data = {"course_url": COURSE.url, "completed_unit_ids": ["一"]}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert load_checkpoint(path, COURSE.url) == RunCheckpoint(COURSE.url, ["一"], [])
    for invalid in ("二", [1], ["二", None], {}, None):
        path.write_text(json.dumps(dict(data, skipped_unit_ids=invalid)), encoding="utf-8")
        assert load_checkpoint(path, COURSE.url) == RunCheckpoint(COURSE.url)


def test_resume_never_opens_persisted_question(interactive, page):
    runner = interactive
    save_checkpoint(runner.config.state_file, RunCheckpoint(COURSE.url, ["旧"], ["一"]))
    configure_tasks(runner, [FIRST, SECOND], {}, {"二": [PPT]})
    runner._input.side_effect = [""]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    runner.navigator.navigate_to_unit.assert_called_once_with(page, SECOND)
    assert runner.navigator.find_next_unit.call_args_list[0] == call([FIRST, SECOND], {"旧", "一"})
    runner.navigator.scan_units.assert_called_once_with(page, {"旧", "一", "二"})
    assert "完成 1 节视频/PPT，跳过 1 节答题/其他任务" in output(runner)
    assert "已完成 0 个，已跳过 1 个，未完成 1 个" in output(runner)


@pytest.mark.parametrize("mode", ["question", "exception", "external"])
def test_question_loses_sidebar_then_recovers_chapters(interactive, page, mode):
    runner = interactive
    configure_tasks(runner, [FIRST, SECOND], {"二": [VIDEO]}, {})
    runner._input.side_effect = ["", ""]
    page.context = SimpleNamespace(pages=[page])
    page.bring_to_front = Mock()

    def navigate(active, unit):
        assert active is page
        if unit == FIRST:
            active.url = "https://example.org/question"
            active.context.pages.append(SimpleNamespace(url="https://example.org/quiz"))
            if mode == "exception":
                raise RuntimeError("external link")
            return mode == "question"
        return True

    runner.navigator.navigate_to_unit.side_effect = navigate
    runner.navigator.scan_units.side_effect = [[], [FIRST, SECOND], [FIRST, SECOND]]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    page.bring_to_front.assert_called_once_with()
    runner.navigator.open_course_chapters.assert_called_once_with(page, COURSE)
    assert runner.navigator.navigate_to_unit.call_args_list == [call(page, FIRST), call(page, SECOND)]
    assert runner.checkpoint.skipped_unit_ids == ["一"]
    assert runner.checkpoint.completed_unit_ids == ["二"]


def test_unrecoverable_catalog_after_navigation_failures(interactive):
    runner = interactive
    configure_tasks(runner, [FIRST, SECOND], {}, {})
    runner._input.side_effect = [""]
    runner.navigator.navigate_to_unit.side_effect = [False, False]
    runner.navigator.scan_units.return_value = []
    runner.navigator.open_course_chapters.side_effect = RuntimeError("catalog lost")
    assert runner.run(nullcontext) is RunnerState.ERROR
    assert runner.navigator.navigate_to_unit.call_count == 2
    assert runner.checkpoint.skipped_unit_ids == ["一", "二"]
    assert runner.checkpoint.completed_unit_ids == []
    runner.notifier.notify_info.assert_not_called()


def test_unsuccessful_ppt_is_retryable_and_does_not_block_later_unit(interactive):
    runner = interactive
    configure_tasks(runner, [FIRST, SECOND], {}, {"一": [PPT], "二": [PPT_TWO]})
    runner._input.side_effect = [""]
    runner.player.complete_ppt_task.side_effect = [PptCompletionResult(False, error="超时"), BOTTOM]
    assert runner.run(nullcontext) is RunnerState.ERROR
    assert runner.checkpoint.completed_unit_ids == ["二"]
    assert runner.checkpoint.skipped_unit_ids == []
    assert "超时" in output(runner)
    runner.notifier.notify_info.assert_not_called()


def test_cli_describes_supported_tasks():
    description = cli.build_parser().description
    assert "仅处理视频和 PPT" in description and "自动跳过答题、写作" in description


def test_standalone_quiz_is_skipped_but_video_quiz_waits(interactive, page):
    runner = interactive
    configure_tasks(runner, [FIRST, SECOND], {"二": [VIDEO]}, {})
    runner._input.side_effect = ["", ""]
    quiz = AuthAlertEvent(AuthAlertKind.POPUP_QUIZ, "课堂测验", "请作答")
    runner.guard.detect_non_login_auth.return_value = quiz
    runner.guard.is_auth_cleared.side_effect = [False, True]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert runner.checkpoint.skipped_unit_ids == ["一"]
    assert runner.checkpoint.completed_unit_ids == ["二"]
    runner.notifier.notify_auth_required.assert_called_once_with(quiz)
    assert runner.guard.is_auth_cleared.call_args_list == [call(page, quiz)] * 2
    runner.player.ensure_video_task_playing.assert_called_once()


def test_stale_ppt_after_viewer_error_advances_to_next_slide_deck(interactive, page):
    runner = interactive
    configure_tasks(runner, [FIRST], {}, {"一": [PPT, PPT_TWO]})
    runner._input.side_effect = [""]
    runner.player.locate_unfinished_ppt_task.side_effect = None
    runner.player.locate_unfinished_ppt_task.return_value = PPT
    runner.player.list_ppt_tasks.return_value = [PPT, PPT_TWO]
    runner.player.complete_ppt_task.side_effect = [RuntimeError("viewer closed"), BOTTOM]
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert runner.player.complete_ppt_task.call_args_list == [
        call(page, PPT, sleep_fn=ANY), call(page, PPT_TWO, sleep_fn=ANY),
    ]
    assert runner.checkpoint.completed_unit_ids == ["一"]
    assert "viewer closed" in output(runner)


def test_last_external_link_does_not_erase_verified_catalog(interactive):
    runner = interactive
    runner._input.side_effect = [""]
    runner.navigator.navigate_to_unit.side_effect = [False]
    runner.navigator.scan_units.return_value = []
    assert runner.run(nullcontext) is RunnerState.COMPLETED
    assert runner.checkpoint.skipped_unit_ids == ["一"]
    assert runner.checkpoint.completed_unit_ids == []
    runner.player.get_available_speeds.assert_not_called()
