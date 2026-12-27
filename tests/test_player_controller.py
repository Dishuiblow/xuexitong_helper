"""Exercise the synchronous player with DOM doubles and offline document viewers."""

import sys
from html import escape
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error, sync_playwright

from xuexitong_helper.contracts import (
    PlaybackStatus, PlayerControllerProtocol, PptCompletionResult, PptTask, SelectorConfig, VideoTask,
)
from xuexitong_helper.player_controller import PlayerController


class MockLocator:
    def __init__(self, text="", *, visible=True, on_click=None, **attrs):
        self.text = text
        self.visible = visible
        self.attrs = attrs
        self.on_click = on_click
        self.clicks = 0

    def is_visible(self):
        return self.visible

    def inner_text(self, **kwargs):
        return self.text

    def get_attribute(self, name, **kwargs):
        return self.attrs.get(name)

    def click(self, **kwargs):
        self.clicks += 1
        if self.on_click:
            self.on_click()


class MockVideo(MockLocator):
    def __init__(self, **state):
        super().__init__()
        self.state = dict(paused=True, ended=False, currentTime=10.0,
                          duration=90.0, playbackRate=1.0, muted=False)
        self.state.update(state)
        self.actions = []
        self.locked = False

    def evaluate(self, script, arg=None, **kwargs):
        if "video.muted =" in script:
            self.actions.append("mute")
            self.state["muted"] = arg
        elif "video.playbackRate =" in script:
            self.actions.append("rate")
            if not self.locked:
                self.state["playbackRate"] = arg
        elif "video.play()" in script:
            self.actions.append("play")
            self.state["paused"] = False
        elif "currentTime" in script:
            return self.state.copy()
        elif "element.closest" in script:
            return None
        elif "playbackRate" in script:
            return self.state["playbackRate"]
        elif "paused" in script:
            return self.state["paused"]
        else:
            raise AssertionError(script)


class MockMatches:
    def __init__(self, elements):
        self.elements = elements

    def all(self):
        return self.elements

    @property
    def first(self):
        return self.elements[0] if self.elements else MockLocator(visible=False)


class MockFrame:
    def __init__(self, *videos, url="", children=()):
        self.url = url
        self.child_frames = children
        self.dom = {"video": videos}

    def locator(self, selector):
        if selector == "video:visible":
            return MockMatches([v for v in self.dom["video"] if v.visible])
        return MockMatches(self.dom.get(selector, []))


class MockPage:
    def __init__(self, main, *frames):
        self.main_frame = main
        self.frames = [main, *frames]
        self.url = main.url
        self.title = Mock(return_value="课程视频")
        self.is_closed = Mock(return_value=False)


@pytest.fixture
def player():
    return PlayerController()


def test_protocol_and_nested_module_preferred_over_main_video(player):
    assert isinstance(player, PlayerControllerProtocol)
    module = MockFrame(MockVideo(), url="https://example.org/ananas/modules/video/index.html")
    middle = MockFrame(children=[module])
    main = MockFrame(MockVideo(), children=[middle])
    assert player.locate_video_frame(MockPage(main, middle)) is module


def test_flat_frame_list_and_visible_main_fallback(player):
    hidden = MockVideo()
    hidden.visible = False
    main = MockFrame(hidden)
    other = MockFrame(MockVideo())
    assert player.locate_video_frame(MockPage(main, other)) is other
    visible = MockVideo()
    main.dom["video"] = [hidden, visible]
    assert player.locate_video_frame(MockPage(main)) is main
    assert player.ensure_playing_and_speed(MockPage(main)).is_playing
    assert not hidden.actions


def test_loading_module_does_not_displace_ready_video(player):
    module = MockFrame(url="/ananas/modules/video/")
    main = MockFrame(MockVideo())
    assert player.locate_video_frame(MockPage(main, module)) is main
    assert player.locate_video_frame(MockPage(module)) is module
    assert player.read_status(MockPage(module)).error


def test_newest_ready_tab_wins_without_changing_playback(player):
    older = MockPage(MockFrame(MockVideo(paused=False)))
    video = MockVideo(paused=False, currentTime=0, playbackRate=1.5)
    frame = MockFrame(video)
    ready = MockPage(MockFrame(url="https://example.org/course"), frame)
    pending = MockPage(MockFrame(MockVideo(currentTime=0)))
    finished = MockPage(MockFrame(MockVideo(ended=True)))
    closed = MockPage(MockFrame(MockVideo(paused=False)))
    closed.is_closed.return_value = True
    context = Mock(pages=[older, ready, pending, finished, closed])
    result = player.find_active_video_session(context)
    assert result.is_ready and result.page is ready and result.frame is frame
    assert result.page_url == ready.url and result.page_title == "课程视频"
    assert result.status == player.read_status(ready)
    assert result.reason == "已检测到视频已开启并正在播放"
    assert not video.actions
    older.is_closed.assert_not_called()
    closed.title.assert_not_called()


def test_paused_after_progress_is_ready(player):
    page = MockPage(MockFrame(MockVideo(paused=True, currentTime=2)))
    result = player.find_active_video_session((page,))
    assert result.is_ready and result.page is page and not result.status.is_playing


@pytest.mark.parametrize("ended, reason", [
    (True, "当前视频已播放完毕，请切换到未完成的视频节并点击播放"),
    (False, "已检测到视频元素但尚未开启播放，请先在 Edge 中点击播放并调好倍速"),
])
def test_newest_inactive_candidate_keeps_details(player, ended, reason):
    older = MockPage(MockFrame(MockVideo(ended=not ended, currentTime=0)))
    page = MockPage(MockFrame(MockVideo(ended=ended, currentTime=90 if ended else 0)))
    result = player.find_active_video_session([older, page])
    assert not result.is_ready and result.reason == reason
    assert result.page is page and result.frame is page.main_frame
    assert result.status == player.read_status(page)


def test_empty_pages_and_loading_frames_have_no_video(player):
    loading = MockPage(MockFrame(url="/ananas/modules/video/"))
    for pages in ([], [MockPage(MockFrame()), loading]):
        result = player.find_active_video_session(pages)
        assert not result.is_ready and result.page is result.frame is result.status is None
        assert result.reason == "未在当前 Edge 标签页中检测到视频，请先选好课程并进入具体视频页面"


@pytest.mark.parametrize("label, attrs, speed", [
    ("2x", {}, 2.0), ("2.0X", {}, 2.0), ("2 倍速", {}, 2.0),
    ("1.5×", {}, 1.5), ("", {"data-speed": "2.0"}, 2.0),
    ("", {"data-rate": "1.25"}, 1.25), ("", {"aria-label": "2x"}, 2.0),
])
def test_native_speed_menu_matches_exact_option(label, attrs, speed):
    video = MockVideo()
    frame = MockFrame(video)
    wrong = MockLocator("12x")
    option = MockLocator(label, visible=False, **attrs,
                         on_click=lambda: video.state.update(playbackRate=speed))
    menu = MockLocator(on_click=lambda: setattr(option, "visible", True))
    frame.dom.update({".menu": [menu], ".option": [wrong, option]})
    player = PlayerController(SelectorConfig(
        speed_menu_selectors=[".menu"], speed_option_selectors=[".option"]
    ))
    assert player.enforce_speed(frame, speed) == (True, speed)
    assert (menu.clicks, option.clicks, wrong.clicks) == (1, 1, 0)
    assert "rate" not in video.actions


@pytest.mark.parametrize("menu", ["absent", "ineffective", "detached"])
def test_speed_fallback_after_missing_or_failed_ui(player, menu):
    video = MockVideo()
    frame = MockFrame(video)

    def detach():
        raise Error("detached")

    option = MockLocator("2x", on_click=detach if menu == "detached" else None)
    if menu != "absent":
        frame.dom[".vjs-playback-rate"] = [MockLocator()]
        frame.dom["[data-speed]"] = [option]
    assert player.enforce_speed(frame) == (True, 2.0)
    assert video.actions == ["rate"]
    assert option.clicks == int(menu != "absent")


def test_actual_rate_is_verified_even_when_browser_ignores_assignment(player):
    video = MockVideo()
    video.locked = True
    assert player.enforce_speed(MockFrame(video)) == (False, 1.0)


def test_speed_in_tolerance_does_not_toggle_menu(player):
    menu = MockLocator()
    frame = MockFrame(MockVideo(playbackRate=1.95))
    frame.dom[".vjs-playback-rate"] = [menu]
    assert player.enforce_speed(frame) == (True, 1.95)
    assert menu.clicks == 0


def test_mute_before_play_and_reapply_after_rate_reset(player):
    video = MockVideo()
    page = MockPage(MockFrame(video))
    status = player.ensure_playing_and_speed(page)
    assert status == PlaybackStatus(True, False, 10, 90, 2, True, speed_applied=True)
    assert video.actions == ["mute", "play", "rate"]
    video.state["playbackRate"] = 1.0
    assert not player.read_status(page).speed_applied
    assert player.ensure_playing_and_speed(page).speed_applied
    assert video.state["playbackRate"] == 2.0
    assert video.actions.count("play") == 1


@pytest.mark.parametrize("button_works", [True, False])
def test_play_button_then_fallback_and_custom_settings(player, button_works):
    video = MockVideo(muted=True)
    frame = MockFrame(video)
    button = MockLocator(on_click=lambda: video.state.update(paused=not button_works))
    frame.dom["button.vjs-big-play-button"] = [button]
    page = MockPage(frame)
    status = player.ensure_playing_and_speed(page, target_speed=1.5, muted=False)
    assert button.clicks == 1
    assert ("play" in video.actions) != button_works
    assert status == PlaybackStatus(True, False, 10, 90, 1.5, False, speed_applied=True)
    assert player.read_status(page) == status


@pytest.mark.parametrize("ended, time, badge, expected", [
    (True, 10, False, True), (False, 88.5, False, True),
    (False, 88.49, False, False), (False, 10, True, True),
])
def test_completion_and_no_restart(player, ended, time, badge, expected):
    video = MockVideo(ended=ended, currentTime=time)
    frame = MockFrame(video)
    frame.dom[".ans-job-finished"] = [MockLocator(visible=badge)]
    page = MockPage(frame)
    status = player.read_status(page)
    assert status.ended is expected
    assert not video.actions
    if expected:
        assert player.ensure_playing_and_speed(page).ended
        assert "play" not in video.actions
        assert not player.recover_if_stalled(page, status, 30, 25)


@pytest.mark.parametrize("duration", [0.0, float("nan"), float("inf"), None])
def test_unknown_duration_and_unrelated_completion_in_main_page(player, duration):
    main = MockFrame()
    main.dom[".ans-job-finished"] = [MockLocator()]
    frame = MockFrame(MockVideo(paused=False, duration=duration))
    status = player.read_status(MockPage(main, frame))
    assert status.is_playing and not status.ended
    assert status.duration == 0.0


def test_badge_in_current_iframe_wrapper(player):
    main = MockFrame()
    frame = MockFrame(MockVideo(paused=False))
    frame.parent_frame = main
    wrapper = Mock()
    wrapper.evaluate.return_value = True
    frame.frame_element = Mock(return_value=wrapper)
    status = player.read_status(MockPage(main, frame))
    assert status.ended and not status.is_playing
    wrapper.dispose.assert_called_once()


def test_ended_snapshot_uses_requested_speed_without_restarting(player):
    video = MockVideo(ended=True, playbackRate=1.5)
    status = player.ensure_playing_and_speed(MockPage(MockFrame(video)), target_speed=1.5)
    assert status.ended and status.speed_applied
    assert not video.actions


@pytest.mark.parametrize("paused", [True, False])
def test_stall_timeout_retries_even_when_video_claims_to_be_playing(player, paused):
    video = MockVideo(paused=paused)
    page = MockPage(MockFrame(video))
    status = player.read_status(page)
    assert not player.recover_if_stalled(page, status, 24.9, 25)
    assert not video.actions
    assert player.recover_if_stalled(page, status, 25, 25)
    assert video.actions == ["mute", "play", "rate"]
    assert player.read_status(page) == PlaybackStatus(True, False, 10, 90, 2, True, True)


def test_no_video_returns_safe_status_and_no_recovery(player):
    page = MockPage(MockFrame())
    assert player.locate_video_frame(page) is None
    status = player.ensure_playing_and_speed(page, muted=False)
    assert status == PlaybackStatus(False, False, 0, 0, 1, False, error="video_frame_not_found")
    assert player.read_status(page).error == "video_frame_not_found"
    assert not player.recover_if_stalled(page, status, 30, 25)
    assert player.enforce_speed(page.main_frame) == (False, 1.0)


def video_card(parent, video, *, finished=False, url="/ananas/modules/video/", **attrs):
    frame = MockFrame(video, url=url)
    frame.parent_frame = parent
    iframe = Mock()
    iframe.get_attribute.side_effect = attrs.get
    iframe.evaluate.return_value = finished
    frame.frame_element = Mock(return_value=iframe)
    return frame


def test_nested_tasks_are_ordered_unique_and_scoped_to_their_own_card(player):
    cards = MockFrame()
    cards.dom[".ans-job-finished"] = [MockLocator()]
    first = video_card(cards, MockVideo(), finished=True, objectid="a", jobid="other", title="甲")
    second = video_card(cards, MockVideo(), data='{"jobid":"b","name":"乙"}')
    cards.child_frames = [first, second]
    page = MockPage(MockFrame(children=[cards]), cards, first)
    assert player.list_video_tasks(page) == [
        VideoTask("a", first, True, 0, "甲"), VideoTask("b", second, False, 1, "乙"),
    ]
    assert player.locate_unfinished_video_frame(page).frame is second
    assert player.locate_video_frame(page) is second
    second.dom["video"][0].state["ended"] = True
    assert player.list_video_tasks(page)[1].completed
    assert player.locate_unfinished_video_frame(page) is None
    assert player.locate_video_frame(page) is first


def test_session_completion_skips_first_even_before_badge_refresh(player):
    main = MockFrame()
    first = video_card(main, MockVideo(), jobid="task_1")
    second = video_card(main, MockVideo(), data='{"objectId":"task_2"}')
    page = MockPage(main, first, second)
    task = player.locate_unfinished_video_frame(page)
    assert task.frame is first and task.task_id == "task_1"
    done = {task.task_id}
    assert player.locate_unfinished_video_frame(page, done) == VideoTask("task_2", second, index=1)
    assert player.locate_unfinished_video_frame(page, done | {"task_2"}) is None


def test_nested_card_precedes_later_sibling_in_frame_tree(player):
    first = MockFrame(MockVideo())
    second = MockFrame(MockVideo())
    main = MockFrame(children=[MockFrame(children=[first]), second])
    page = MockPage(main)
    assert [task.frame for task in player.list_video_tasks(page)] == [first, second]
    assert player.locate_video_frame(page) is first


def test_missing_video_and_fallback_task_ids(player):
    loading = MockFrame(url="/ananas/modules/video/")
    assert player.list_video_tasks(MockPage(loading)) == []
    assert player.locate_unfinished_video_frame(MockPage(loading)) is None
    first = video_card(loading, MockVideo(), url="/video?objectId=abc%201", data="invalid")
    second = MockFrame(MockVideo())
    assert player.list_video_tasks(MockPage(loading, first, second)) == [
        VideoTask("abc 1", first), VideoTask("video-1", second, index=1),
    ]


def test_task_control_and_status_stay_on_requested_frame(player):
    main = MockFrame()
    other = MockVideo()
    first = video_card(main, other, jobid="a")
    video = MockVideo(currentTime=32, muted=True)
    second = video_card(main, video, jobid="b")
    page = MockPage(main, first, second)
    task = VideoTask("b", second, index=1)
    expected = PlaybackStatus(True, False, 32, 90, 1.5, False, True)
    assert player.ensure_video_task_playing(page, task, 1.5, False) == expected
    assert video.actions == ["mute", "play", "rate"]
    assert not other.actions
    first.frame_element.return_value.evaluate.return_value = True
    assert player.read_video_task_status(page, task) == expected
    second.frame_element.return_value.evaluate.return_value = True
    status = player.read_video_task_status(page, task)
    assert status.ended and not status.is_playing
    assert player.ensure_video_task_playing(page, task, 1.5) == status
    assert video.actions == ["mute", "play", "rate"]


def test_task_does_not_finish_early_or_switch_to_another_frame(player):
    first = MockFrame(MockVideo())
    second = MockFrame(MockVideo(currentTime=89))
    page = MockPage(first, second)
    task = VideoTask("b", second)
    assert not player.read_video_task_status(page, task).ended
    second.dom["video"] = []
    assert player.read_video_task_status(page, task).error == "video_not_found"
    assert player.ensure_video_task_playing(page, task).error == "video_not_found"
    assert not first.dom["video"][0].actions


@pytest.mark.parametrize("labels, expected", [
    (["1.5倍速", "1x", "1.25x", "1X", "0.4x", "2.5×", "12x"], [1.0, 1.25, 1.5]),
    (["2.0×", "1.5x", "1x"], [1.0, 1.5, 2.0]),
    (["1倍"], [1.0]),
    (["倍速", "2.5x"], [1.0, 1.25, 1.5, 2.0]),
    ([], [1.0, 1.25, 1.5, 2.0]),
])
def test_available_speeds_from_course_menu(player, labels, expected):
    frame = MockFrame(MockVideo())
    frame.dom[".vjs-playback-rate .vjs-menu-item"] = [MockLocator(label) for label in labels]
    assert player.get_available_speeds(MockPage(frame)) == expected


def test_available_speeds_opens_only_the_requested_menu_and_reads_attributes(player):
    first = MockFrame(MockVideo())
    first.dom["[data-speed]"] = [MockLocator("2x")]
    frame = MockFrame(MockVideo())
    page = MockPage(first, frame)

    def expand():
        frame.dom["[data-speed]"] = [MockLocator(**{"data-speed": "1.5"})]
        frame.dom["button[data-rate]"] = [MockLocator("正常", **{"data-rate": "1"})]

    menu = MockLocator(on_click=expand)
    frame.dom[".vjs-playback-rate"] = [menu]
    assert player.get_available_speeds(page, frame) == [1.0, 1.5]
    assert player.get_available_speeds(page, frame) == [1.0, 1.5]
    assert menu.clicks == 1
    assert not frame.dom["video"][0].actions


def test_speed_selection_uses_menu_already_opened_by_discovery(player):
    video = MockVideo()
    video.locked = True
    frame = MockFrame(video)
    option = MockLocator("1.5x", visible=False, on_click=lambda: video.state.update(playbackRate=1.5))
    menu = MockLocator(on_click=lambda: setattr(option, "visible", not option.visible))
    frame.dom[".vjs-playback-rate"] = [menu]
    frame.dom[".vjs-playback-rate .vjs-menu-item"] = [option, MockLocator("2x", disabled="")]
    assert player.get_available_speeds(MockPage(frame)) == [1.5]
    assert player.enforce_speed(frame, 1.5) == (True, 1.5)
    assert option.clicks == menu.clicks == 1
    assert not video.actions


def test_ppt_discovery_in_mixed_nested_frames(player):
    cards = MockFrame()

    def card(url="", finished=False, **attrs):
        frame = MockFrame(url=url)
        frame.parent_frame = cards
        element = Mock()
        element.get_attribute.side_effect = attrs.get
        element.evaluate.return_value = finished
        frame.frame_element = Mock(return_value=element)
        return frame

    pdf = card("/ananas/modules/pdf/", True, jobid="j1", objectid="o1")
    ppt = card("/ananas/modules/ppt/?objectId=p%202")
    data = card(data='{"name":"slides.PPTX","objectId":"o3"}')
    doc = card("/modules/doc/", objectid="o4")
    marked = card(**{"class": "ans-insertdoc-online", "data": '{"jobid":"j5"}'})
    viewer = card()
    viewer.dom["#viewerContainer"] = [MockLocator()]
    video = card(data='{"type":".pdf"}')
    video.dom["video"] = [MockVideo()]
    work = card("/ananas/modules/work/", data='{"type":".ppt"}')
    work.dom["#panView"] = [MockLocator()]
    cards.child_frames = [
        video, pdf, work, ppt, data, card("/modules/video/", data='{"name":"x.pdf"}'),
        card("/insertbbs", **{"class": "ans-insertdoc-online"}), doc, marked,
        card("/modules/ppt/?jobid=j1"), viewer,
    ]
    page = MockPage(MockFrame(children=[cards]), cards, video, ppt)
    expected = [
        PptTask("j1", pdf, True), PptTask("p 2", ppt, index=1),
        PptTask("o3", data, index=2, title="slides.PPTX"), PptTask("o4", doc, index=3),
        PptTask("j5", marked, index=4), PptTask("ppt-5", viewer, index=5),
    ]
    assert player.list_ppt_tasks(page) == expected
    assert player.locate_unfinished_ppt_task(page) == expected[1]
    assert player.locate_unfinished_ppt_task(page, {"p 2"}) == expected[2]
    assert player.locate_unfinished_ppt_task(page, {t.task_id for t in expected}) is None


def test_ppt_completed_and_detached_viewers(player):
    frame = MockFrame()
    frame.evaluate = Mock(side_effect=Error("viewer detached"))
    page = MockPage(frame)
    assert player.complete_ppt_task(page, PptTask("done", frame, True)) == PptCompletionResult(True, True)
    frame.evaluate.assert_not_called()
    assert player.complete_ppt_task(page, PptTask("gone", frame)) == PptCompletionResult(
        False, error="viewer detached"
    )


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        try:
            instance = playwright.chromium.launch(
                channel="msedge" if sys.platform == "win32" else None, headless=True
            )
        except Error as exc:
            if "not found" in str(exc) or "doesn't exist" in str(exc):
                pytest.skip("Offline viewer checks require Edge or Playwright Chromium")
            raise
        yield instance
        instance.close()


@pytest.fixture
def viewer_page(browser):
    page = browser.new_page(viewport={"width": 1280, "height": 720})
    yield page
    page.close()


def test_ppt_scroll_and_badges_are_scoped_in_dom_order(player, viewer_page):
    page = viewer_page
    content = """
        <div id="panView" style="overflow:auto;height:300px"><div style="height:1300px"></div></div>
        <script>
            window.positions = [];
            panView.onscroll = () => {
                positions.push(panView.scrollTop);
                if (panView.scrollTop === 1000)
                    frameElement.closest('.ans-attach-ct').classList.add('ans-job-finished');
            };
        </script>
    """
    page.set_content(f"""
        <div class="ans-attach-ct" id="second">
            <div class="ans-attach-ct"><i class="ans-job-finished"></i></div>
            <iframe jobid="second" data='{{"type":".pdf"}}' srcdoc="{escape(content)}"></iframe>
        </div>
    """)
    page.evaluate("""() => document.body.insertAdjacentHTML('afterbegin',
        '<div class="ans-attach-ct"><i class="ans-job-finished"></i>' +
        '<iframe class="ans-insertdoc-online" jobid="first"></iframe></div>')""")
    tasks = player.list_ppt_tasks(page)
    assert [(t.task_id, t.completed) for t in tasks] == [("first", True), ("second", False)]
    pauses = []
    result = player.complete_ppt_task(page, tasks[1], sleep_fn=pauses.append)
    assert result == PptCompletionResult(True, True)
    assert tasks[1].frame.evaluate("Array.from(new Set(positions))") == [240, 480, 720, 960, 1000]
    assert pauses == [0.15] * 5
    assert player.locate_unfinished_ppt_task(page) is None
    assert player.complete_ppt_task(page, tasks[1], max_steps=0) == result


def test_ppt_next_button_stops_on_last_page(player, viewer_page):
    page = viewer_page
    page.set_content("""
        <div id="panView"><span id="pageNum">1</span></div>
        <button class="nextBtn" hidden>hidden</button>
        <button class="next-page" onclick="if (++pageNum.textContent === 4) this.disabled=true">
            下一页
        </button>
    """)
    task = player.locate_unfinished_ppt_task(page)
    result = player.complete_ppt_task(page, task, sleep_fn=lambda _: None, max_steps=3)
    assert result == PptCompletionResult(True, True, 3)
    assert page.locator("#pageNum").inner_text() == "4"
    assert page.locator(".next-page").is_disabled()


def test_ppt_unresponsive_page_number_stops_without_claiming_completion(player, viewer_page):
    page = viewer_page
    page.set_content('<div class="panView"><input id="pageNumber" value="2"></div>'
                     '<button class="nextBtn">下一页</button>')
    task = player.locate_unfinished_ppt_task(page)
    result = player.complete_ppt_task(page, task, sleep_fn=lambda _: None)
    assert not result.completed and not result.scrolled_to_bottom and result.error


def test_ppt_step_limit_and_delayed_badge(player, viewer_page):
    page = viewer_page
    page.set_content('<div class="img-list" style="height:3000px"></div>')
    task = player.locate_unfinished_ppt_task(page)
    result = player.complete_ppt_task(page, task, sleep_fn=lambda _: None, max_steps=1)
    assert not result.completed and not result.scrolled_to_bottom and result.error
    assert page.evaluate("scrollY") == 576
    assert player.complete_ppt_task(page, task, sleep_fn=lambda _: None).completed
    assert page.evaluate("scrollY + innerHeight === document.scrollingElement.scrollHeight")


def test_ppt_rechecks_height_after_lazy_loading(player, viewer_page):
    page = viewer_page
    page.set_content("""
        <div id="viewerContainer" style="height:200px;overflow:auto">
            <div style="height:400px"></div>
        </div>
    """)
    task = player.locate_unfinished_ppt_task(page)
    positions = []

    def wait_for_images(seconds):
        positions.append(page.evaluate("viewerContainer.scrollTop"))
        if len(positions) == 1:
            page.evaluate("viewerContainer.firstElementChild.style.height = '800px'")

    result = player.complete_ppt_task(page, task, sleep_fn=wait_for_images, max_steps=3)
    assert result.completed and positions[:3] == [200, 400, 600]
