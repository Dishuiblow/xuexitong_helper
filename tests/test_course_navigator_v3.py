"""Offline navigation tests using real DOMs and locally fulfilled requests."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error, sync_playwright

from xuexitong_helper.contracts import CourseInfo, SelectorConfig, TaskKind, TaskUnit
from xuexitong_helper.course_navigator import CourseNavigator, parse_chapter_order


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        for channel in (None, "msedge", "chrome"):
            try:
                instance = playwright.chromium.launch(channel=channel, headless=True)
                break
            except Error as exc:
                if "doesn't exist" not in str(exc) and "not found" not in str(exc):
                    raise
        else:
            pytest.skip("No local Chromium, Edge or Chrome installation")
        yield instance
        instance.close()


@pytest.fixture
def page(browser):
    context = browser.new_context()
    context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=""))
    yield context.new_page()
    context.close()


@pytest.mark.parametrize("title, expected", [
    ("1.2 函数的极限", (1, 2)),
    ("1.10 无穷小", (1, 10)),
    (" 第2章 第3节 导数", (2, 3)),
    ("2-1 矩阵", (2, 1)),
    ("3.2.11 例题", (3, 2, 11)),
    ("导学 2025", (10**9, 7)),
])
def test_chapter_order(title, expected):
    assert parse_chapter_order(title, 7) == expected


def test_next_preserves_ties_and_skips_finished_saved_and_readings():
    units = [
        TaskUnit("a", "导学"), TaskUnit("b", "1.10", order_key=(1, 10)),
        TaskUnit("c", "1.1", order_key=(1, 1), completed=True),
        TaskUnit("d", "1.2", order_key=(1, 2), has_video=False),
        TaskUnit("e", "1.2", order_key=(1, 2)), TaskUnit("f", "1.2", order_key=(1, 2)),
        TaskUnit("g", "1.3", order_key=(1, 3)),
    ]
    nav = CourseNavigator()
    assert nav.find_next_unit(units) is units[4]
    assert nav.find_next_unit(units, {"e"}) is units[5]
    assert nav.find_next_unit(units, {"e", "f"}) is units[6]
    assert nav.find_next_unit(units, {"b", "e", "f", "g"}) is units[0]


def test_discover_from_home_frames_and_open_tabs(page):
    page.goto("https://mooc1.chaoxing.com/mycourse/studentstudy?courseid=11")
    page.set_content("<title>在学</title>")
    home = page.context.new_page()
    home.goto("https://i.chaoxing.com/")
    home.set_content("""
        <a href="/mycourse/studentcourse?courseId=10" title="英语">进入</a>
        <iframe id="frame_content" src="https://mooc1.chaoxing.com/mooc2-ans/visit/interaction"></iframe>
    """)
    home.frames[1].set_content("""
        <li class="course" data-course-id="ignored">
          <a href="../mycourse/stu?courseId=11"><span class="course-name">数学</span></a>
          <span class="line2">王老师</span>
        </li>
        <div class="course-info" data-course-id="12"
             onclick="window.open('/mycourse/studentcourse?classId=2')">
          <span title="线性代数">线性…</span><div class="teacher">李老师</div>
        </div>
        <li class="course"><a href="/settings">设置</a></li>
        <li class="course"><a href="javascript:void(0)">更多</a></li>
        <a href="/mycourse/studentcourse?courseId=99"> </a>
        <li class="course"><a href="/mycourse/studentcourse?classId=4"><h3>历史</h3></a></li>
    """)
    extra = page.context.new_page()
    extra.goto("https://mooc1.chaoxing.com/mooc2-ans/mycourse/stu?courseid=13")
    extra.set_content("<title>化学</title>")
    nav = CourseNavigator()
    cards = nav.list_courses(home)
    assert [card.title for card in cards] == ["英语", "数学", "线性代数", "历史"]
    assert [card.course_id for card in cards[:3]] == ["10", "11", "12"]
    assert cards[1].url == "https://mooc1.chaoxing.com/mooc2-ans/mycourse/stu?courseId=11"
    assert cards[2].url == "https://mooc1.chaoxing.com/mycourse/studentcourse?classId=2"
    assert [card.teacher for card in cards] == ["", "王老师", "李老师", ""]
    assert cards[3].course_id
    courses = nav.list_courses(page.context)
    assert [c.course_id for c in courses] == [c.course_id for c in cards] + ["13"]
    assert [c.title for c in courses] == ["英语", "数学", "线性代数", "历史", "化学"]
    closed = Mock(is_closed=Mock(return_value=True))
    assert nav.list_courses(SimpleNamespace(pages=[closed])) == []
    closed.locator.assert_not_called()


def test_open_chapters_in_popup_from_click_only_card(page):
    page.set_content("""
        <iframe name="cards"></iframe>
    """)
    page.frames[1].set_content("""
        <li class="course" data-course-id="42" onclick="openCourse()"><h3>物理</h3></li>
        <script>
        function openCourse() {
            const other = window.open();
            other.document.body.innerHTML = '<a title="章节">章节</a>';
            other.document.querySelector('a').onclick = () => {
                other.setTimeout(() => {
                    other.document.body.innerHTML = '<div class="chapter_item">1.1 力</div>';
                }, 100);
            };
        }
        </script>
    """)
    nav = CourseNavigator()
    course, = nav.list_courses(page)
    result = nav.open_course_chapters(page, course)
    assert result != page
    assert nav.scan_units(result)[0].title == "1.1 力"


def test_open_chapter_tab_popup_after_direct_navigation(page):
    url = "https://mooc1.chaoxing.com/mooc2-ans/mycourse/stu?courseId=2"
    page.route(url, lambda route: route.fulfill(content_type="text/html", body="""
        <li dataname="zj"><a onclick="window.open('/chapters')">show</a></li>
    """))
    page.context.route("**/chapters", lambda route: route.fulfill(
        content_type="text/html", body='<div class="chapter_item">2.1</div>'
    ))
    nav = CourseNavigator()
    result = nav.open_course_chapters(page, CourseInfo("2", "数学", url))
    assert page.url == url
    assert result.url.endswith("/chapters")
    assert nav.scan_units(result)[0].title == "2.1"


def test_existing_catalog_skips_tab_and_reads_progress_in_frame(page):
    page.set_content("""
        <a title="章节" onclick="this.remove()">章节</a>
        <iframe id="frame_content-zj" name="zj"></iframe>
    """)
    page.frames[1].set_content("""
        <ul class="catalog_level"><li>章标题
          <div class="chapter_item" id="u10">
            <a class="catalog_name" href="#">1.10 无穷小</a>
            <span class="catalog_jindu"><i class="catalog_points_wi"></i></span>
          </div>
          <div class="chapter_item" id="u2"><span class="catalog_name">1.2 函数</span>
            <i class="catalog_points_yi"></i></div>
          <div class="chapter_item" id="u3"><span class="catalog_name">1.3 极限</span>
            <i class="catalog_points_wi"></i><i class="catalog_points_yi"></i></div>
        </li></ul>
    """)
    nav = CourseNavigator()
    assert nav.open_course_chapters(page, CourseInfo("a", "数学", "")) == page
    assert page.locator("a").count() == 1
    units = nav.scan_units(page)
    assert [u.unit_id for u in units] == ["u10", "u2", "u3"]
    assert [u.order_key for u in units] == [(1, 10), (1, 2), (1, 3)]
    assert [u.completed for u in units] == [False, True, False]
    assert nav.find_next_unit(units) is units[2]
    assert units[0].metadata["frame_name"] == "zj"
    assert units[0].metadata["frame_url"] == page.frames[1].url
    assert units[0].metadata["click_selector"] == ".catalog_name"


def test_sidebar_counts_parent_filter_and_inner_click(page):
    page.set_content("""
        <div class="posCatalog_level"><div>第2章
          <div class="posCatalog_select" id="a">
            <span class="posCatalog_name">2-1 矩阵</span><i class="orangeNew">0</i>
          </div>
          <div class="posCatalog_select" id="b"><i class="icon_Completed"></i>
            <span class="posCatalog_name" onclick="getTeacherAjax(this)">2-2 行列式</span>
            <i class="jobUnfinishCount">剩余 12 项</i>
          </div>
        </div></div>
        <li id="cur3"><i class="icon_Completed"></i>2-3</li>
        <li id="cur4"><i class="orangeNew">1</i>2-4</li>
        <script>function getTeacherAjax(node) {
            setTimeout(() => node.parentNode.classList.add('active'), 100);
        }</script>
    """)
    nav = CourseNavigator()
    units = nav.scan_units(page, {"cur4"})
    assert [u.unit_id for u in units] == ["a", "b", "cur3", "cur4"]
    assert [u.unfinished_count for u in units] == [0, 12, None, 1]
    assert [u.completed for u in units] == [True, False, True, True]
    unit = nav.find_next_unit(units)
    assert unit.title == "2-2 行列式"
    assert unit.metadata["click_selector"] == ".posCatalog_name"
    assert nav.navigate_to_unit(page, unit)
    assert page.locator("#b.active").count() == 1


def test_media_and_untyped_chapters_follow_natural_order(page):
    page.set_content("""
        <div data-unit-id="slides" data-type="ppt">1.10 总结</div>
        <div data-unit-id="unknown" class="posCatalog_select">
            <span class="posCatalog_name">1.3 例题</span><i class="orangeNew">2</i>
        </div>
        <div data-unit-id="notes" data-type="PDF">1.2 笔记</div>
        <div data-unit-id="movie" data-type="video">1.11 演示</div>
    """)
    nav = CourseNavigator()
    units = nav.scan_units(page)
    assert all(u.has_video for u in units)
    assert units[1].unfinished_count == 2
    assert units[3].metadata["task_kind"] == TaskKind.VIDEO.value
    done = set()
    for expected in ("notes", "unknown", "slides", "movie"):
        assert nav.find_next_unit(units, done).unit_id == expected
        done.add(expected)
    assert nav.find_next_unit(units, done) is None


def test_document_hints_identify_ppt_tasks(page):
    page.set_content("""
        <div class="chapter_item" data-type="ppt">1</div>
        <div class="chapter_item" data-type="pptx">2</div>
        <div class="chapter_item" data-type="pdf">3</div>
        <div class="chapter_item" data-task-type="document">4</div>
        <div class="chapter_item"><i class="icon-ppt"></i>5</div>
        <div class="chapter_item"><img alt="课件">6</div>
        <div class="chapter_item">7 讲义</div>
        <div class="chapter_item">8 PPT演示</div>
        <div class="chapter_item"><img src="https://example.org/icons/ppt.svg">9</div>
    """)
    units = CourseNavigator().scan_units(page)
    assert len(units) == 9
    assert all(u.has_video and u.metadata["task_kind"] == TaskKind.PPT.value for u in units)


def test_explicit_non_media_tasks_override_document_hints(page):
    types = ["quiz", "work", "exam", "homework", "discuss", "bbs", "questionnaire"]
    page.set_content("".join(
        f'<div class="chapter_item" data-type="{kind}">课件 {kind}</div>' for kind in types
    ) + '<div class="chapter_item" data-has-video="false" data-type="ppt">讲义</div>')
    nav = CourseNavigator()
    units = nav.scan_units(page)
    assert len(units) == len(types) + 1
    assert all(not u.has_video and u.metadata["task_kind"] == TaskKind.OTHER.value for u in units)
    assert nav.find_next_unit(units) is None


@pytest.mark.parametrize("module", ["pdf", "ppt"])
def test_only_document_iframe_changes(page, module):
    page.set_content(f"""
        <iframe src="https://example.org/ananas/modules/{module}/index.html?id=1"></iframe>
        <button class="chapter_item" onclick="document.querySelector('iframe').src =
            'https://example.org/ananas/modules/{module}/index.html?id=2'">1.2 讲义</button>
    """)
    nav = CourseNavigator()
    unit, = nav.scan_units(page)
    assert nav.navigate_to_unit(page, unit)
    assert page.locator("iframe").get_attribute("src").endswith("id=2")
    assert not page.locator("video").count()


def test_main_iframe_source_change_before_navigation_commits(page):
    page.set_content("""
        <iframe name="content" id="iframe" srcdoc="原任务"></iframe>
        <button class="chapter_item" onclick="document.querySelector('iframe').src =
            'https://example.org/lesson/2'">1.2</button>
    """)
    nav = CourseNavigator()
    unit, = nav.scan_units(page)
    assert nav.navigate_to_unit(page, unit)
    assert page.frames[1].url == "about:srcdoc"


@pytest.mark.parametrize("link", [
    'href="#" onclick="window.open(\'/work/2\'); return false"',
    'href="/work/2" target="_blank"',
])
def test_task_popup_preserves_catalog(page, link):
    page.goto("https://example.org/catalog")
    page.set_content(f'<a class="chapter_item" {link}>点进去回答问题</a>')
    nav = CourseNavigator()
    unit, = nav.scan_units(page)
    assert nav.navigate_to_unit(page, unit)
    assert page.url == "https://example.org/catalog"
    assert page.context.pages[-1].url == "https://example.org/work/2"


def test_task_link_in_content_changes_without_video_or_navigation(page):
    page.set_content("""
        <button class="chapter_item" onclick="document.querySelector('main a').href =
            '/work/2'">1.2</button>
        <button class="chapter_item" onclick="void(0)">1.3</button>
        <main><a href="/work/1">点进去回答问题</a></main>
    """)
    nav = CourseNavigator()
    changed, unchanged = nav.scan_units(page)
    assert nav.navigate_to_unit(page, changed)
    assert not nav.navigate_to_unit(page, unchanged)


def test_detect_same_url_video_frame_reload_and_reject_noop(page):
    page.set_content("""
        <iframe id="iframe" src="https://example.org/video"></iframe>
        <div class="posCatalog_select" id="u" onclick="document.querySelector('iframe').src='https://example.org/video'">
          <span class="posCatalog_name">2.1</span></div>
        <div class="posCatalog_select" id="v" onclick="void(0)">2.2</div>
    """)
    nav = CourseNavigator()
    first, second = nav.scan_units(page)
    assert nav.navigate_to_unit(page, first)
    assert not nav.navigate_to_unit(page, second)


def test_nested_course_link_without_query_id_and_non_course_navigation(page):
    page.set_content("""
        <base href="https://mooc1.chaoxing.com/">
        <li class="course" data-course-id="42">
          <a href="/mooc2-ans/mycourse/stu?classId=9">物理</a>
          <div class="teacher">赵老师</div>
        </li>
        <a href="/mycourse/studentcourse?courseId=81" title="章节">章节</a>
        <a href="/mycourse/studentcourse?courseId=82"><img alt="图标"></a>
    """)
    card, = CourseNavigator().list_courses(page)
    assert (card.course_id, card.title, card.teacher) == ("42", "物理", "赵老师")


def test_same_handler_does_not_merge_rows_and_custom_click_selector(page):
    page.set_content("""
        <div class="posCatalog_level">
          <div onclick="choose(this)"><span class="go">1.10</span></div>
          <div onclick="choose(this)"><span class="go">1.2</span></div>
        </div>
        <script>function choose(node) {node.classList.add('active')}</script>
    """)
    nav = CourseNavigator(SelectorConfig(chapter_click_selectors=[".go"]))
    units = nav.scan_units(page)
    assert [unit.title for unit in units] == ["1.10", "1.2"]
    assert units[1].metadata["click_selector"] == ".go"
    assert nav.navigate_to_unit(page, units[1])
    assert page.locator(".active").inner_text() == "1.2"


def test_switch_inside_catalog_frame_via_location_change(page):
    page.set_content('<iframe name="catalog" src="https://example.org/catalog"></iframe>')
    frame = page.frames[1]
    frame.set_content("""
        <div class="chapter_item" onclick="location.href='/lesson'">1.1</div>
    """)
    nav = CourseNavigator()
    unit, = nav.scan_units(page)
    assert nav.navigate_to_unit(page, unit)
    assert frame.url == "https://example.org/lesson"


TASK_PAGE = """
    <title>学习任务</title>
    <div data-unit-id="shell" data-completed="true">已完成</div>
    <iframe id="frame_content-rw" srcdoc="
        <div class='chapter_item' data-completed='true'>作业一</div>
        <div data-unit-id='hw2' data-completed='true'>作业二</div>"></iframe>
"""


@pytest.mark.parametrize("hidden_chapters", [
    "",
    """<iframe hidden id="frame_content-zj" srcdoc="<div class='chapter_item'>1.1</div>"></iframe>""",
])
def test_finished_homework_is_not_a_catalog(page, hidden_chapters):
    page.set_content(TASK_PAGE + hidden_chapters)
    nav = CourseNavigator()
    assert nav.is_on_task_tab(page)
    assert nav.scan_units(page) == []
    match = nav.find_chapter_page(page)
    assert not match.found and match.on_task_tab and match.units == []
    assert (match.page, match.page_url, match.page_title) == (page, page.url, "学习任务")
    assert match.reason == "当前停留在课程「任务/作业」页，请在 Edge 中点击左侧「章节」进入章节目录页后再按回车扫描"


def test_excluded_and_hidden_frame_subtrees_are_ignored(page):
    page.set_content("""
        <iframe name="frame_content-zy"></iframe>
        <iframe id="frame_content-ks" src="https://example.org/studentcourse"></iframe>
        <iframe style="display:none"></iframe>
        <iframe name="catalog"></iframe>
    """)
    for frame in page.frames[1:4]:
        frame.set_content("""
            <div class="chapter_item">误扫</div>
            <iframe srcdoc="<div class='chapter_item'>嵌套误扫</div>"></iframe>
        """)
    page.frame(name="catalog").set_content('<div class="chapter_item">2.1</div>')
    unit, = CourseNavigator().scan_units(page)
    assert unit.title == "2.1"
    assert unit.metadata["frame_index"] == 4


def test_excluded_frame_urls(page):
    paths = ["work/list", "mooc2/work", "exam/list", "exam", "homework", "task", "notice",
             "bbs", "mooc2-ans/visit/interaction"]
    page.set_content("".join(f'<iframe src="https://example.org/{path}"></iframe>' for path in paths))
    for frame in page.frames[1:]:
        frame.set_content('<div class="chapter_item">误扫</div>')
    assert CourseNavigator().scan_units(page) == []


@pytest.mark.parametrize("sidebar", ['id="coursetree"', 'class="posCatalog_select"'])
def test_visible_study_sidebar_overrides_active_task_navigation(page, sidebar):
    page.goto("https://mooc1.chaoxing.com/mycourse/studentstudy")
    page.set_content(f"""
        <li dataname="hd" class="curNav">活动</li>
        <div hidden {sidebar} data-unit-id="real">1.1</div>
    """)
    nav = CourseNavigator()
    assert nav.is_on_task_tab(page)
    assert nav.scan_units(page) == []
    page.locator("div").evaluate("node => node.hidden = false")
    assert not nav.is_on_task_tab(page)
    assert [u.unit_id for u in nav.scan_units(page)] == ["real"]


def test_find_newest_chapters_across_tabs_and_preserve_checkpoint(page):
    nav = CourseNavigator()
    home = nav.find_chapter_page(page)
    assert not home.found and not home.on_task_tab and home.page is None and not home.units
    assert home.reason == "未在当前 Edge 标签页中检测到课程「章节」目录，请先在 Edge 中打开目标课程并进入「章节」页面"
    older = page.context.new_page()
    older.set_content('<div class="chapter_item">旧课程</div>')
    chapters = page.context.new_page()
    chapters.goto("https://example.org/course")
    chapters.set_content("""
        <title>数学</title>
        <div class="chapter_item">导航</div>
        <iframe id="frame_content-rw"></iframe>
        <iframe src="https://example.org/mycourse/studentcourse"></iframe>
    """)
    chapters.frames[2].set_content("""
        <div data-unit-id="first">1.1 函数</div>
        <div data-unit-id="next">1.2 极限</div>
    """)
    task = page.context.new_page()
    task.set_content(TASK_PAGE)
    assert not nav.is_on_task_tab(chapters)
    match = nav.find_chapter_page(page.context, {"first"})
    assert match.found and not match.on_task_tab
    assert (match.page, match.page_url, match.page_title) == (chapters, chapters.url, "数学")
    assert match.reason == "已定位课程「章节」目录"
    assert [(u.title, u.completed) for u in match.units] == [("1.1 函数", True), ("1.2 极限", False)]
    chapters.close()
    assert nav.find_chapter_page(SimpleNamespace(pages=[task, chapters])).page == task


@pytest.mark.parametrize("tab", [
    '<li dataname="zj"><a onclick="showChapters()">目录</a></li>',
    '<button onclick="showChapters()">课程章节</button>',
    '<div onclick="showChapters()"><span>章节目录</span></div>',
])
def test_open_switches_from_finished_tasks_and_waits_for_same_url_catalog(page, tab):
    url = "https://mooc1.chaoxing.com/mooc2-ans/mycourse/stu?courseId=7"
    html = TASK_PAGE + tab + """
        <iframe id="frame_content-zj" hidden></iframe>
        <script>
        function showChapters() {
            document.querySelector('#frame_content-rw').hidden = true;
            const chapters = document.querySelector('#frame_content-zj');
            chapters.hidden = false;
            setTimeout(() => {
                chapters.contentDocument.body.innerHTML = '<div class="chapter_item">1.1 函数</div>';
            }, 250);
        }
        </script>
    """
    page.route(url, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
    nav = CourseNavigator()
    assert nav.open_course_chapters(page, CourseInfo("7", "数学", url)) == page
    assert page.url == url
    assert page.frames[2].locator(".chapter_item").count() == 1
    assert [u.title for u in nav.scan_units(page)] == ["1.1 函数"]
