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
    CourseNavigatorProtocol,
    DetectedVideoSession,
    GuardDetectorProtocol,
    NotifierProtocol,
    NotifyResult,
    PlaybackStatus,
    PlayerControllerProtocol,
    RunCheckpoint,
    RunnerState,
    TaskUnit,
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
def runner(tmp_path):
    config = AppConfig(state_file=str(tmp_path / "progress.json"))
    auth = create_autospec(AuthManagerProtocol, instance=True)
    auth.ensure_logged_in.return_value = True
    nav = create_autospec(CourseNavigatorProtocol, instance=True)
    nav.scan_units.return_value = [FIRST]
    nav.find_next_unit.side_effect = lambda units, ids: next(
        (unit for unit in units if unit.unit_id not in ids), None
    )
    nav.navigate_to_unit.return_value = True
    player = create_autospec(PlayerControllerProtocol, instance=True)
    player.ensure_playing_and_speed.return_value = PLAYING
    player.read_status.return_value = ENDED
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
    assert runner.run_on_page(page, max_cycles=2) is RunnerState.ERROR
    assert runner.checkpoint.completed_unit_ids == []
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


@pytest.fixture
def detected(page):
    page.url = "https://example.org/course/1"
    return DetectedVideoSession(
        True, page=page, page_url=page.url, page_title=FIRST.title,
        status=replace(PLAYING, playback_rate=1.5),
    )


@pytest.mark.parametrize("answer", ["n", " NO ", EOFError, KeyboardInterrupt])
def test_cancel_before_detection(runner, answer):
    runner._input.side_effect = [answer]
    assert runner.run_interactive(object()) is RunnerState.INIT
    assert "Edge 窗口保持打开" in runner._print.call_args.args[0]
    runner.player.find_active_video_session.assert_not_called()
    runner.navigator.scan_units.assert_not_called()


def test_interactive_retries_then_monitors_selected_page(runner, detected):
    context = object()
    runner._input.side_effect = ["?", " y ", "Y", " YES "]
    detect = runner.player.find_active_video_session
    detect.side_effect = [
        DetectedVideoSession(False, reason="视频尚未播放"),
        DetectedVideoSession(True, page=None, reason="页面已关闭"),
        detected,
    ]
    runner.player.read_status.return_value = detected.status
    assert runner.run_interactive(context, max_cycles=1) is RunnerState.PLAYING
    assert runner._input.call_args_list == [call(
        "是否已选好课、调好倍速并开启视频？输入 y 检测并启动，输入 n 退出（Edge 将保持打开）[y/n]: "
    )] * 4
    assert detect.call_args_list == [call(context)] * 3
    output = "\n".join(item.args[0] for item in runner._print.call_args_list)
    assert "请输入 y 或 n" in output
    assert "检测未通过：视频尚未播放" in output and "检测未通过：页面已关闭" in output
    assert FIRST.title in output and "1.5" in output and "非登录认证提醒" in output
    runner.auth.ensure_logged_in.assert_not_called()
    runner.player.read_status.assert_called_once_with(detected.page)
    runner.player.ensure_playing_and_speed.assert_not_called()
    runner.navigator.scan_units.assert_not_called()
    runner.navigator.navigate_to_unit.assert_not_called()


def test_interactive_waits_for_human_and_advances_in_place(runner, detected):
    page = detected.page
    runner._input.return_value = "y"
    runner.player.find_active_video_session.return_value = detected
    event = AuthAlertEvent(AuthAlertKind.POPUP_QUIZ, "弹题", "请人工处理")
    runner.guard.detect_non_login_auth.side_effect = [event, None, None, None]
    runner.guard.is_auth_cleared.side_effect = [False, True]
    runner.player.read_status.side_effect = [
        detected.status, ENDED, replace(PLAYING, playback_rate=1.0), ENDED,
    ]
    runner.navigator.scan_units.return_value = [replace(FIRST, url=page.url), SECOND]
    states = []
    runner._log = states.append
    assert runner.run_interactive(object(), max_cycles=8) is RunnerState.COMPLETED
    assert states[:3] == ["playing", "waiting_human", "playing"]
    runner.notifier.notify_auth_required.assert_called_once_with(event)
    assert runner.guard.is_auth_cleared.call_args_list == [call(page, event)] * 2
    assert runner.guard.detect_non_login_auth.call_args_list[0].kwargs["is_initial_login_phase"] is False
    assert runner.player.ensure_playing_and_speed.call_args_list == [
        call(page, target_speed=1.5, muted=True)
    ] * 3
    assert runner.config.target_speed == 2.0
    runner.navigator.open_course.assert_not_called()
    runner.navigator.navigate_to_unit.assert_called_once_with(page, SECOND)
    assert runner.navigator.scan_units.call_count == 2
    saved = load_checkpoint(runner.config.state_file, page.url)
    assert saved.completed_unit_ids == [FIRST.unit_id, SECOND.unit_id]
    assert saved.last_state == "completed"


def test_interactive_checks_new_chapter_before_playing(runner, detected):
    runner._input.return_value = "y"
    runner.player.find_active_video_session.return_value = replace(detected, status=None)
    runner.navigator.scan_units.return_value = [FIRST, SECOND]
    event = AuthAlertEvent(AuthAlertKind.SESSION_EXPIRED, "掉线", "请重新登录")
    runner.guard.detect_non_login_auth.side_effect = [None, event]
    runner.guard.is_auth_cleared.return_value = False
    assert runner.run_interactive(object(), max_cycles=4) is RunnerState.WAITING_HUMAN
    runner.notifier.notify_auth_required.assert_called_once_with(event)
    runner.navigator.navigate_to_unit.assert_called_once_with(detected.page, SECOND)
    runner.player.ensure_playing_and_speed.assert_not_called()
    runner.player.read_status.assert_called_once_with(detected.page)
    assert runner.checkpoint.completed_unit_ids == [FIRST.unit_id]


@pytest.mark.parametrize("preserve,rate,expected", [(True, 1.5, 1.5), (False, 1.5, 2.0), (True, 0, 2.0)])
def test_interactive_speed_for_stall_recovery(runner, detected, preserve, rate, expected):
    runner.config.preserve_user_speed = preserve
    runner.config.stall_timeout_sec = 3
    runner._input.return_value = "y"
    detected.status.playback_rate = rate
    runner.player.find_active_video_session.return_value = detected
    runner.player.read_status.return_value = replace(PLAYING, playback_rate=1.0)
    assert runner.run_interactive(object(), max_cycles=2) is RunnerState.PLAYING
    runner.player.ensure_playing_and_speed.assert_called_with(
        detected.page, target_speed=expected, muted=True
    )
    assert runner.player.recover_if_stalled.call_args.kwargs["target_speed"] == expected


def test_native_cancel_never_attaches(runner):
    runner._input.side_effect = ["?", "n"]
    assert runner.run(nullcontext) is RunnerState.INIT
    runner.auth.start_detached_browser.assert_called_once_with(runner.config)
    runner.auth.attach_detached_session.assert_not_called()
    runner.auth.disconnect_session.assert_not_called()
    runner.auth.launch_detached_session.assert_not_called()
    runner.player.find_active_video_session.assert_not_called()


def test_native_attach_only_during_detection_and_monitoring(runner, detected):
    playwright = object()
    session = BrowserSession(detached=True, cdp_url="http://127.0.0.1:9222")
    auth = runner.auth
    auth.start_detached_browser.return_value = session
    redirect = SimpleNamespace(url="https://example.org/login?token=private", title="登录")
    first = Mock(pages=[redirect, detected.page])
    second = Mock(pages=[detected.page])
    contexts = iter([first, second])

    def attach(pw, current):
        current.context = next(contexts)
        return current

    auth.attach_detached_session.side_effect = attach
    auth.disconnect_session.side_effect = lambda current: setattr(current, "context", None)
    runner._input.side_effect = ["y", "y"]
    runner.player.find_active_video_session.side_effect = [
        DetectedVideoSession(False, reason="视频尚未播放"), detected
    ]
    runner.navigator.scan_units.return_value = []
    events = Mock()
    events.attach_mock(auth.start_detached_browser, "start")
    events.attach_mock(runner._input, "prompt")
    events.attach_mock(auth.attach_detached_session, "attach")
    events.attach_mock(runner.player.find_active_video_session, "detect")
    events.attach_mock(runner.player.read_status, "monitor")
    events.attach_mock(auth.disconnect_session, "disconnect")
    assert runner.run(lambda: nullcontext(playwright)) is RunnerState.COMPLETED
    assert events.method_calls == [
        call.start(runner.config),
        call.prompt(ANY), call.attach(playwright, session), call.detect(first),
        call.disconnect(session),
        call.prompt(ANY), call.attach(playwright, session), call.detect(second),
        call.monitor(detected.page), call.disconnect(session),
    ]
    output = "\n".join(item.args[0] for item in runner._print.call_args_list)
    assert "视频尚未播放" in output and "标签页" in output
    assert "课程名称" in output and detected.page.url in output
    assert "https://example.org/login" in output and "token=private" not in output
    auth.launch_detached_session.assert_not_called()
    first.close.assert_not_called()
    second.close.assert_not_called()


def test_native_disconnect_on_detection_error_then_monitor_interrupt(runner, detected):
    session = BrowserSession(context=Mock(), detached=True)
    runner.auth.start_detached_browser.return_value = session
    runner.auth.attach_detached_session.return_value = session
    runner._input.side_effect = ["y", "y"]
    runner.player.find_active_video_session.side_effect = [RuntimeError("tab closed"), detected]
    runner.player.read_status.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        runner.run(nullcontext)
    assert runner.auth.disconnect_session.call_args_list == [call(session), call(session)]
    session.context.close.assert_not_called()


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
