"""Exercise the state machine without a browser or real notifications."""

import json
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, create_autospec

import pytest

from xuexitong_helper import cli
from xuexitong_helper.contracts import (
    AppConfig,
    AuthAlertEvent,
    AuthAlertKind,
    AuthManagerProtocol,
    CourseNavigatorProtocol,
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
    )


def test_login_failure_is_silent(runner, page):
    runner.auth.ensure_logged_in.return_value = False
    assert runner.state is RunnerState.INIT
    assert runner.run_on_page(page) is RunnerState.ERROR
    runner.auth.ensure_logged_in.assert_called_once_with(page, runner.config)
    runner.guard.detect_non_login_auth.assert_not_called()
    runner.notifier.notify_auth_required.assert_not_called()
    runner.navigator.scan_units.assert_not_called()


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
    context = runner.auth.launch_context.return_value
    context.pages = []
    context.new_page.side_effect = RuntimeError("page closed")
    assert runner.run(nullcontext) is RunnerState.ERROR
    context.close.assert_called_once_with()


def test_cli_defaults_and_overrides():
    config, args = cli.parse_config([])
    assert config == AppConfig()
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
        enable_desktop_toast=False, enable_sound_alert=False,
    )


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
    [(RunnerState.COMPLETED, 0), (RunnerState.ERROR, 1), (KeyboardInterrupt, 130)],
)
def test_cli_wiring(monkeypatch, tmp_path, notifier_factory, outcome, code):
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
    run.assert_called_once_with()
    for factory in factories:
        assert factory.call_args.kwargs["selectors"].captcha_selectors == ["#custom"]
