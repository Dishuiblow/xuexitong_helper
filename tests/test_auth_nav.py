"""Offline tests for manual sign-in, catalog discovery and navigation."""

from unittest.mock import Mock, patch

import pytest
from playwright.sync_api import Error, sync_playwright

from xuexitong_helper.auth_profile import AuthManager
from xuexitong_helper.contracts import (
    AppConfig,
    AuthManagerProtocol,
    CourseNavigatorProtocol,
    SelectorConfig,
    TaskUnit,
)
from xuexitong_helper.course_navigator import CourseNavigator


COURSE = "https://i.chaoxing.com/course/123"
LOGIN = "https://passport2.chaoxing.com/login?next=course"


def test_protocols():
    assert isinstance(AuthManager(), AuthManagerProtocol)
    assert isinstance(CourseNavigator(), CourseNavigatorProtocol)


@pytest.mark.parametrize(
    "channel, attempts",
    [
        ("msedge", ["msedge"]),
        ("msedge", ["msedge", "chrome"]),
        ("msedge", ["msedge", "chrome", None]),
        ("chrome", ["chrome"]),
        ("chrome", ["chrome", None]),
        ("chromium", [None]),
    ],
)
def test_launch_context(tmp_path, channel, attempts):
    profile = tmp_path / "new" / "profile"
    config = AppConfig(profile_dir=str(profile), browser_channel=channel, headless=True)
    playwright = Mock()
    launch = playwright.chromium.launch_persistent_context
    context = object()
    launch.side_effect = [Error("unavailable")] * (len(attempts) - 1) + [context]

    assert AuthManager().launch_context(playwright, config) is context
    assert profile.is_dir()
    assert [c.kwargs.get("channel") for c in launch.call_args_list] == attempts
    if attempts[-1] is None:
        assert "channel" not in launch.call_args.kwargs
    for invocation in launch.call_args_list:
        assert invocation.kwargs["user_data_dir"] == str(profile)
        assert invocation.kwargs["headless"] is True
        assert set(invocation.kwargs["args"]) >= {
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--autoplay-policy=no-user-gesture-required",
        }


def test_no_available_browser(tmp_path):
    playwright = Mock()
    playwright.chromium.launch_persistent_context.side_effect = Error("missing")
    with pytest.raises(Error, match="missing"):
        AuthManager().launch_context(playwright, AppConfig(profile_dir=str(tmp_path)))


def auth_page(url, **elements):
    page = Mock(url=url)

    def locator(selector):
        matches = Mock()
        matches.all.return_value = [
            Mock(is_visible=Mock(return_value=visible)) for visible in elements.get(selector, [])
        ]
        return matches

    page.locator.side_effect = locator
    return page


@pytest.mark.parametrize(
    "url, elements, expected",
    [
        (LOGIN, {".user-info": [True]}, False),
        ("about:blank", {"#coursetree": [True]}, False),
        ("https://chaoxing.com.example.org/", {".user-info": [True]}, False),
        (COURSE, {}, False),
        (COURSE, {".chapter_item": [True]}, True),
        (COURSE, {"input#pwd": [False], ".user-info": [True]}, True),
        (COURSE, {"input#pwd": [False, True], ".user-info": [True]}, False),
        (COURSE, {"#coursetree": [False]}, False),
    ],
)
def test_login_detection(url, elements, expected):
    assert AuthManager().is_logged_in(auth_page(url, **elements)) is expected


def test_login_detection_during_redirect():
    page = Mock(url=COURSE)
    page.locator.side_effect = Error("execution context destroyed")
    assert AuthManager().is_logged_in(page) is False


def test_existing_session():
    page = auth_page(COURSE, **{"#coursetree": [True]})
    prompt = Mock()
    assert AuthManager().ensure_logged_in(page, AppConfig(), prompt)
    prompt.assert_not_called()
    page.goto.assert_not_called()
    page.wait_for_timeout.assert_not_called()


@pytest.mark.parametrize("start", ["", "about:blank", "https://example.org/?chaoxing.com"])
def test_manual_sign_in(start):
    page = auth_page(start, **{".personalName": [True]})
    page.goto.side_effect = lambda *args, **kwargs: setattr(page, "url", LOGIN)
    prompt = Mock()
    sleep = Mock(side_effect=lambda delay: setattr(page, "url", COURSE))
    assert AuthManager().ensure_logged_in(page, AppConfig(), prompt, sleep)
    page.goto.assert_called_once_with("https://i.chaoxing.com/", wait_until="domcontentloaded")
    prompt.assert_called_once()
    assert "手动" in prompt.call_args.args[0]
    sleep.assert_called_once_with(2.0)


def test_manual_timeout_uses_console_only(capsys):
    page = auth_page(LOGIN)
    with patch("xuexitong_helper.auth_profile.time.monotonic", side_effect=[0, 0, 1]):
        assert AuthManager().ensure_logged_in(page, AppConfig(), timeout_sec=1) is False
    assert "登录" in capsys.readouterr().out
    page.wait_for_timeout.assert_called_once_with(1000)
    page.goto.assert_not_called()


def test_next_unit_skips_completed_checkpoint_and_nonvideo():
    units = [
        TaskUnit("1", "finished", completed=True),
        TaskUnit("2", "saved"),
        TaskUnit("3", "reading", has_video=False),
        TaskUnit("4", "next"),
        TaskUnit("5", "later"),
    ]
    navigator = CourseNavigator()
    assert navigator.find_next_unit(units, {"2"}) is units[3]
    assert navigator.find_next_unit(units, {"2", "4", "5"}) is None
    assert navigator.find_next_unit([]) is None


def test_url_navigation_and_wait_fallback():
    page = Mock()
    page.goto.side_effect = [TypeError("unsupported wait_until"), None, Error("offline")]
    navigator = CourseNavigator()
    unit = TaskUnit("id", "title", url=COURSE)
    assert navigator.navigate_to_unit(page, unit)
    page.goto.assert_called_with(COURSE)
    assert not navigator.navigate_to_unit(page, unit)


@pytest.fixture(scope="module")
def browser():
    # Exercise the catalog JavaScript against local HTML, without a live account.
    with sync_playwright() as playwright:
        for channel in (None, "msedge", "chrome"):
            try:
                instance = playwright.chromium.launch(channel=channel, headless=True)
                break
            except Error as error:
                if "doesn't exist" not in str(error) and "not found" not in str(error):
                    raise
        else:
            pytest.skip("No local Chromium, Edge or Chrome installation")
        yield instance
        instance.close()


@pytest.fixture
def page(browser):
    page = browser.new_page(offline=True)
    page.set_content("""
        <base href="https://i.chaoxing.com/course/">
        <section data-chapter-title="第一章">
          <div class="chapter_item" id="intro"><b class="icon_Completed"></b>简介</div>
          <a class="posCatalog_select" id="ignored" data-unit-id="saved" href="lesson">
            <span class="orangeNew"></span>复习
          </a>
          <div data-unit-id="notes" data-has-video="false">讲义</div>
          <a class="chapter_item" href="next">下一课</a>
        </section>
        <iframe id="frame_content"></iframe>
    """)
    frame = page.frames[1]
    frame.set_content("""
        <div class="chapter"><h3>第二章</h3>
          <div data-unit-id="saved">重复项</div>
          <button class="chapter_item" onclick="selectUnit('u5')">实验</button>
          <div class="chapter_item" data-completed="true">小结</div>
          <div class="chapter_item" data-type="quiz">测验</div>
        </div>
        <script>function selectUnit(id) { document.body.dataset.selected = id }</script>
    """)
    yield page
    page.close()


def test_catalog_order_identity_and_progress(page):
    nav = CourseNavigator()
    units = nav.scan_units(page, {"saved"})
    assert [unit.title for unit in units] == [
        "简介", "复习", "讲义", "下一课", "实验", "小结", "测验"
    ]
    assert [unit.unit_id for unit in units[:5]] == [
        "intro", "saved", "notes", "https://i.chaoxing.com/course/next", "u5"
    ]
    assert units[1].url == "https://i.chaoxing.com/course/lesson"
    assert [unit.completed for unit in units] == [True, True, False, False, False, True, False]
    assert units[0].chapter_title == "第一章"
    assert units[4].chapter_title == "第二章"
    assert units[4].url == ""
    assert not units[2].has_video and not units[6].has_video
    assert nav.find_next_unit(units) is units[3]
    fresh = nav.scan_units(page)
    assert not fresh[1].completed
    assert fresh[5].unit_id == units[5].unit_id != units[6].unit_id


def test_click_in_frame_after_catalog_reordered(page):
    nav = CourseNavigator()
    unit = nav.scan_units(page)[4]
    assert unit.metadata["frame_index"] == 1
    frame = page.frames[1]
    frame.locator("[data-unit-id=saved]").evaluate("node => node.remove()")
    assert nav.navigate_to_unit(page, unit)
    assert frame.locator("body").get_attribute("data-selected") == "u5"
    assert nav.navigate_to_unit(page, TaskUnit("unknown", "实验", url="javascript:void(0)"))
    assert not nav.navigate_to_unit(page, TaskUnit("missing", "不存在"))


def test_custom_selectors_and_conflicting_badges(page):
    page.set_content("""
        <article class="done">A</article>
        <article class="done"><span class="pending"></span>B</article>
    """)
    nav = CourseNavigator(SelectorConfig(
        chapter_item_selectors=["article"],
        finished_badge_selectors=[".done"],
        unfinished_badge_selectors=[".pending"],
    ))
    assert [unit.completed for unit in nav.scan_units(page)] == [True, False]


def test_nested_link_keeps_parent_badges_and_click_target(page):
    page.set_content("""
        <section class="catalog_level">
          <div class="chapter_item" data-unit-id="outer">
            <i class="icon_Completed"></i>
            <a id="inner" href="#" onclick="this.textContent='selected'; return false">A</a>
          </div>
          <a id="next" href="#">B</a>
        </section>
    """)
    nav = CourseNavigator()
    units = nav.scan_units(page)
    assert [unit.unit_id for unit in units] == ["outer", "next"]
    assert units[0].completed
    assert nav.navigate_to_unit(page, units[0])
    assert page.locator("#inner").text_content() == "selected"
