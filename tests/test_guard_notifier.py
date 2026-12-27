"""Offline checks for read-only guard detection and local notifications."""

import base64
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xuexitong_helper.contracts import (
    AuthAlertEvent,
    AuthAlertKind as Kind,
    GuardDetectorProtocol,
    NotifierProtocol,
    NotifyResult,
    SelectorConfig,
)
from xuexitong_helper.guard_detector import GuardDetector
from xuexitong_helper.notifier import WindowsNotifier, build_balloon_ps_script


class Frame:
    """Small synchronous Playwright double with rendered text and selector matches."""

    def __init__(self, text="", *, url="about:blank", parent=None, visible=True):
        self.url = url
        self.text = text
        self.parent_frame = parent
        self.visible = visible
        self.matches = {}
        self.src = ""

    def frame_element(self):
        return SimpleNamespace(
            is_visible=lambda: self.visible, get_attribute=lambda key: self.src, dispose=lambda: None
        )

    def locator(self, selector):
        if selector == "html":
            return SimpleNamespace(
                is_visible=lambda: True,
                inner_text=lambda *, timeout: self.text,
            )
        nodes = [
            SimpleNamespace(is_visible=lambda v=v: v)
            for name in selector.split(",")
            for v in self.matches.get(name.strip(), ())
        ]
        return SimpleNamespace(all=lambda: nodes)


@pytest.fixture
def page():
    root = Frame(url="https://example.test/course/1")
    child = Frame(parent=root)
    root.main_frame = root
    # Playwright Page.frames includes the main frame and all descendants.
    root.frames = [root, child, Frame(parent=child)]
    return root


def test_initial_login_short_circuits(page):
    page.url = "https://passport2.chaoxing.com/login"
    page.matches = {"input#phone": [True], "#captcha": [True]}
    page.text = "输入验证码"
    detector = GuardDetector()
    assert isinstance(detector, GuardDetectorProtocol)
    assert detector.detect_non_login_auth(page, is_initial_login_phase=True) is None
    assert detector.detect_non_login_auth(None, is_initial_login_phase=True) is None


@pytest.mark.parametrize(
    "kind,words",
    [
        (Kind.FACE_VERIFY, "人脸识别 活体检测 身份核验 刷脸认证 拍照验证"),
        (Kind.CAPTCHA, "拖动滑块 请完成安全验证 输入验证码 点击图中 拼图验证"),
        (Kind.POPUP_QUIZ, "课堂测验 答题继续 视频弹题"),
        (Kind.SESSION_EXPIRED, "登录已过期 请重新登录 重新认证"),
        (Kind.UNKNOWN_VERIFY, "安全认证 二次验证 身份认证"),
    ],
)
@pytest.mark.parametrize("index", [0, 2])
def test_visible_keywords_and_event_fields(page, kind, words, index):
    detector = GuardDetector()
    for word in words.split():
        page.frames[index].text = f"提示：{word}。"
        event = detector.detect_non_login_auth(page, course_title="物理", unit_title="力学")
        assert event.kind == kind
        assert event.title and event.message
        assert (event.course_title, event.unit_title) == ("物理", "力学")
        assert event.page_url == page.url
        assert datetime.fromisoformat(event.detected_at).tzinfo is not None
        again = detector.detect_non_login_auth(page, course_title="物理", unit_title="力学")
        assert event.fingerprint and event.fingerprint == again.fingerprint


@pytest.mark.parametrize(
    "selector,kind",
    [
        (".face-verify", Kind.FACE_VERIFY),
        ("#captcha", Kind.CAPTCHA),
        ("#videoquiz", Kind.POPUP_QUIZ),
        (".security-verify", Kind.UNKNOWN_VERIFY),
    ],
)
def test_only_visible_matches_in_visible_frames(page, selector, kind):
    detector = GuardDetector()
    nested = page.frames[-1]
    nested.matches[selector] = [False]
    assert detector.detect_non_login_auth(page) is None
    nested.matches[selector].append(True)
    assert detector.detect_non_login_auth(page).kind == kind
    page.frames[1].visible = False
    nested.text = "人脸识别"
    nested.url = "https://passport2.chaoxing.com/login"
    assert detector.detect_non_login_auth(page) is None


@pytest.mark.parametrize("path", [
    "/ananas/modules/work/index.html", "/insertbbs", "/work/task", "/homework",
    "/doHomeWorkNew", "/bbs", "/exam/start",
])
@pytest.mark.parametrize("index", [0, 1])
def test_work_pages_and_their_descendants_ignore_quiz_matches(page, path, index):
    page.frames[index].url = "https://example.test" + path
    page.frames[index].matches[".tkTopic"] = [True]
    page.frames[index].text = "课堂测验"
    page.frames[2].text = "答题继续"
    page.frames[2].matches["#videoquiz"] = [True]
    assert GuardDetector().detect_non_login_auth(page) is None


@pytest.mark.parametrize("text,kind", [
    ("输入验证码", Kind.CAPTCHA), ("人脸识别", Kind.FACE_VERIFY),
    ("登录已过期", Kind.SESSION_EXPIRED), ("身份认证", Kind.UNKNOWN_VERIFY),
])
def test_work_src_does_not_suppress_other_verification(page, text, kind):
    page.frames[1].src = "/ananas/modules/work/"
    page.frames[2].text = "视频弹题 " + text
    assert GuardDetector().detect_non_login_auth(page).kind == kind


@pytest.mark.parametrize("selector", [".ans-videoquiz", "#videoquiz", "[data-auth-kind='popup_quiz']"])
def test_video_quiz_sibling_of_work_frame_still_blocks(page, selector):
    work = page.frames[1]
    work.url = "/ananas/modules/work/"
    work.matches[".tkTopic"] = [True]
    video = Frame(parent=page, url="/ananas/modules/video/")
    page.frames.append(video)
    video.matches[selector] = [True]
    detector = GuardDetector()
    event = detector.detect_non_login_auth(page)
    assert event.kind == Kind.POPUP_QUIZ
    video.matches.clear()
    assert detector.is_auth_cleared(page, event)


def test_generic_topic_requires_video_context(page):
    page.matches[".tkTopic"] = [True]
    page.text = "课堂测验\n章节作业\n学习提示"
    detector = GuardDetector()
    assert detector.detect_non_login_auth(page) is None
    page.text = ""
    page.url = "/ananas/modules/video/"
    assert detector.detect_non_login_auth(page).kind == Kind.POPUP_QUIZ


def test_global_priority_and_clearance(page):
    page.matches = {".verify-modal": [True], "#videoquiz": [True]}
    page.url = "https://passport2.chaoxing.com/mlogin?from=course"
    detector = GuardDetector()
    quiz = detector.detect_non_login_auth(page)
    assert quiz.kind == Kind.POPUP_QUIZ
    assert not detector.is_auth_cleared(page, quiz)
    page.frames[1].text = "拖动滑块"
    page.frames[2].text = "活体检测"
    assert detector.detect_non_login_auth(page).kind == Kind.FACE_VERIFY
    assert not detector.is_auth_cleared(page, quiz)
    page.frames[2].text = ""
    assert detector.detect_non_login_auth(page).kind == Kind.CAPTCHA
    page.frames[1].text = ""
    del page.matches["#videoquiz"]
    assert detector.is_auth_cleared(page, quiz)
    assert detector.detect_non_login_auth(page).kind == Kind.SESSION_EXPIRED
    page.url = "https://example.test/course"
    generic = detector.detect_non_login_auth(page)
    assert generic.kind == Kind.UNKNOWN_VERIFY
    page.matches.clear()
    assert detector.is_auth_cleared(page, generic)


def test_config_overrides_and_nested_login_redirect(page):
    detector = GuardDetector(
        SelectorConfig(captcha_selectors=["#custom"], login_url_patterns=["example.test/signin"])
    )
    page.matches = {"#captcha": [True], "input#phone": [True]}
    assert detector.detect_non_login_auth(page) is None
    page.frames[-1].url = "https://example.test/signin"
    assert detector.detect_non_login_auth(page).kind == Kind.SESSION_EXPIRED
    page.matches["#custom"] = [True]
    assert detector.detect_non_login_auth(page).kind == Kind.CAPTCHA


def test_cooldown_and_fallback_key():
    now = 10.0
    output, beep, run = Mock(), Mock(), Mock()
    notifier = WindowsNotifier(
        clock_fn=lambda: now, cooldown_sec=30, print_fn=output, beep_fn=beep, runner_fn=run
    )
    assert isinstance(notifier, NotifierProtocol)
    event = AuthAlertEvent(Kind.CAPTCHA, "验证码", "请手动处理", page_url="url1")
    assert notifier.notify_auth_required(event).sent
    now += 29.9
    assert notifier.notify_auth_required(event) == NotifyResult(
        sent=False, suppressed_by_cooldown=True
    )
    event.page_url = "url2"
    assert notifier.notify_auth_required(event).sent
    event.fingerprint = "same"
    assert notifier.notify_auth_required(event).sent
    event.page_url = "url1"
    assert notifier.notify_auth_required(event).suppressed_by_cooldown
    event.fingerprint = ""
    now = 40.0
    assert notifier.notify_auth_required(event).sent
    assert output.call_count == beep.call_count == run.call_count == 4
    assert "验证码" in output.call_args.args[0] and "请手动处理" in output.call_args.args[0]


def test_encoded_balloon_and_info():
    run = Mock()
    notifier = WindowsNotifier(runner_fn=run, print_fn=Mock(), enable_sound_alert=False)
    title = "课程已完成"
    message = "中文 '第一节' $env:USERPROFILE $(1+2) 🎓"
    result = notifier.notify_info(title, message)
    assert result.sent and len(result.channels) == 2
    args = run.call_args.args[0]
    assert "-NoProfile" in args and args[args.index("-WindowStyle") + 1] == "Hidden"
    encoded = args[args.index("-EncodedCommand") + 1]
    script = base64.b64decode(encoded, validate=True).decode("utf-16-le")
    assert script == build_balloon_ps_script(title, message)
    assert title in script and "中文 ''第一节'' $env:USERPROFILE $(1+2) 🎓" in script
    assert "System.Windows.Forms.NotifyIcon" in script
    assert "finally" in script and ".Dispose()" in script
    assert 8 < run.call_args.kwargs["timeout"] < 60
    assert "ShowBalloonTip(1234)" in build_balloon_ps_script("标题", "正文", 1234)


@pytest.mark.parametrize("sound_fails,desktop_fails", [(True, True), (True, False), (False, True)])
def test_channel_failure_isolated(sound_fails, desktop_fails):
    output = Mock()
    notifier = WindowsNotifier(
        print_fn=output,
        beep_fn=Mock(side_effect=OSError("no sound") if sound_fails else None),
        runner_fn=Mock(side_effect=TimeoutError("timeout") if desktop_fails else None),
    )
    result = notifier.notify_auth_required(AuthAlertEvent(Kind.FACE_VERIFY, "人脸识别", "请处理"))
    assert result.sent and not result.suppressed_by_cooldown
    assert "console" in result.channels and result.error
    assert len(result.channels) == 3 - sound_fails - desktop_fails
    assert "人脸识别" in output.call_args.args[0]


def test_disabled_channels_and_no_info_cooldown():
    output, beep, run = Mock(), Mock(), Mock()
    notifier = WindowsNotifier(
        enable_desktop_toast=False, enable_sound_alert=False,
        print_fn=output, beep_fn=beep, runner_fn=run,
    )
    for _ in range(2):
        assert notifier.notify_info("完成", "课程结束") == NotifyResult(True, ["console"])
    assert output.call_count == 2
    beep.assert_not_called()
    run.assert_not_called()
