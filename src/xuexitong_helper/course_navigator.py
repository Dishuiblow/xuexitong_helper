"""Discover courses and follow chapter links or sidebar actions in Playwright."""

from __future__ import annotations

import re
from hashlib import sha256
from typing import Any, Iterator, Optional
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import Error

from .contracts import ChapterPageMatch, CourseInfo, SelectorConfig, TaskKind, TaskUnit


def parse_chapter_order(title: str, fallback_index: int = 0) -> tuple[int, ...]:
    """Only parse a leading number, so dates in an unnumbered title don't sort it."""
    prefix = re.match(r"\s*((?:第\s*\d+\s*[章节讲课]\s*)+|\d+(?:\s*[.．-]\s*\d+)*)", title)
    if not prefix:
        return (10**9, fallback_index)
    return tuple(map(int, re.findall(r"\d+", prefix[1])))


_READ_COURSES = r"""
cards => cards.map(card => {
    const find = selector => card.matches(selector) ? card : card.querySelector(selector);
    const name = find('.course-name') || find('span[title]') || find('h3') || find('a[title]');
    const teacher = find('.line2, .teacher');
    const title = name?.title?.trim() || name?.textContent.trim() || card.title?.trim() ||
        card.textContent.replace(teacher?.textContent || '', '').trim();
    const urls = [];
    const add = value => {
        if (!value || value.startsWith('#')) return;
        try { urls.push(new URL(value, card.baseURI).href); } catch { /* malformed */ }
    };
    let clickable = false;
    for (const node of [card, ...card.querySelectorAll('[href], [onclick]')]) {
        const href = node.getAttribute('href')?.trim() || '';
        const script = node.getAttribute('onclick') || (/^javascript:/i.test(href) ? href : '');
        if (!/^javascript:/i.test(href)) add(href);
        // Extract quoted URL literals only. Never evaluate arbitrary handlers.
        for (const match of script.matchAll(/(['"])([^'"]+)\1/g)) {
            if (match[2].includes('/') || /[?&]courseid=/i.test(match[2])) add(match[2]);
        }
        if (script && !/^(javascript:)?\s*(void\s*\(0\)|return false)?;?$/i.test(script))
            clickable = true;
    }
    return {title, urls, clickable, teacher: teacher?.textContent.trim() || teacher?.title || '',
            id: find('[data-course-id]')?.dataset.courseId?.trim() || ''};
})
"""


# Read a frame in one trip. A CSS union returns a node once, in document order,
# even when several chapter selectors match it.
_READ_CATALOG = r"""
(items, {finished, unfinished, clicks}) => {
  const covered = new Set();
  return items.map(item => {
    if (covered.has(item)) return null;
    // Descendant units must not lend their links or badges to a chapter header.
    const nested = '.posCatalog_select, .chapter_item, li[id^="cur"], [data-unit-id]';
    const children = item.querySelectorAll(nested);
    if (children.length) {
        const own = item.cloneNode(true);
        own.querySelectorAll(nested).forEach(node => node.remove());
        const markers = ['a[href]', '[onclick]', '.catalog_jindu', finished, unfinished]
            .filter(Boolean).join(',');
        if (!own.matches(markers) && !own.querySelector(markers)) return null;
        if (children.length === 1) covered.add(children[0]);
    }
    const link = item.matches('a') ? item : item.querySelector('a');
    if (link) covered.add(link);
    const clickSelector = clicks.find(selector => item.querySelector(selector)) ||
        (link && link !== item ? 'a' : '');
    const target = clickSelector ? item.querySelector(clickSelector) : null;
    if (target) covered.add(target);
    const attr = name => item.getAttribute(name) || target?.getAttribute(name) ||
        link?.getAttribute(name) || children[0]?.getAttribute(name) || '';
    const has = selector => !!selector && (item.matches(selector) || !!item.querySelector(selector));
    let count = null;
    for (const badge of item.querySelectorAll('.orangeNew, .jobUnfinishCount')) {
        const digits = badge.textContent.match(/\d+/);
        if (digits) { count = Number(digits[0]); break; }
    }
    const chapter = item.closest('[data-chapter-title], .chapter, .catalog_level, .ncells');
    const chapterTitle = chapter?.getAttribute('data-chapter-title') ||
        chapter?.querySelector('.chapter-title, .chapter_title, h2, h3')?.textContent || '';
    const href = attr('href').trim();
    const video = (attr('data-has-video') || attr('data-video')).trim();
    const type = (attr('data-type') || attr('data-task-type')).trim().toLowerCase();
    const name = item.querySelector('.title, .chapter_name, .posCatalog_name, .catalog_name');
    let title = attr('data-title') || name?.title || attr('title') || name?.textContent;
    if (!title) {
        const label = (link || item).cloneNode(true);
        const badges = [finished, unfinished, '.catalog_jindu'].filter(Boolean).join(',');
        label.querySelectorAll(badges).forEach(node => node.remove());
        title = label.textContent;
    }
    const documentHint = /ppt|pdf|课件|讲义/i;
    const isDocument = documentHint.test(title) || documentHint.test(item.textContent) ||
        has('img[src*="ppt" i], img[src*="pdf" i]') ||
        [item, ...item.querySelectorAll('[class], [title], [alt], [aria-label]')].some(node =>
            ['class', 'title', 'alt', 'aria-label'].some(key =>
                documentHint.test(node.getAttribute(key) || '')));
    let url = '';
    if (href && !href.startsWith('#') && !/^javascript:/i.test(href)) {
        try { url = new URL(href, item.baseURI).href; } catch { /* use click */ }
    }
    return {
        id: attr('data-unit-id') || attr('id') || item.closest('li[id^="cur"]')?.id || '',
        title: title.trim(),
        chapter: chapterTitle.trim(),
        href: url,
        newTab: attr('target').toLowerCase() === '_blank',
        clickSelector,
        onclick: attr('onclick') || item.querySelector('[onclick]')?.getAttribute('onclick') ||
            (/^javascript:/i.test(href) ? href : ''),
        count,
        completed: count !== null ? count === 0 : has(finished) && !has(unfinished),
        type, video, isDocument
    };
  });
}
"""


def _task_kind(row: dict[str, Any]) -> Optional[TaskKind]:
    """Leave untyped chapters eligible until their content can be inspected."""
    kind = row["type"]
    if row["video"].lower() in {"false", "0", "no"} or kind in {
        "quiz", "work", "exam", "homework", "discuss", "bbs", "questionnaire",
        "text", "audio", "reading",
    }:
        return TaskKind.OTHER
    if kind == "video":
        return TaskKind.VIDEO
    if kind in {"ppt", "pptx", "pdf", "document"} or row["isDocument"]:
        return TaskKind.PPT
    if row["video"].lower() in {"true", "1", "yes"}:
        return TaskKind.VIDEO
    return None


def _http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                and not re.search(r"\s", parsed.netloc) and parsed.port != 0)
    except ValueError:
        return False


def _course_id(url: str, data_id: str = "") -> str:
    for key, value in parse_qsl(urlsplit(url).query):
        if key.lower() == "courseid" and value.strip():
            return value.strip()
    return data_id or sha256(url.encode()).hexdigest()[:16]


def _course_url(url: str, *, card: bool = False) -> bool:
    if not _http_url(url):
        return False
    parsed = urlsplit(url)
    if re.search(r"/(?:mycourse/(?:studentcourse|studentstudy|stu)|mooc2-ans/mycourse)\b",
                 parsed.path, re.I):
        return True
    return card and (
        bool(re.search(r"/course/\w+", parsed.path, re.I))
        or any(key.lower() == "courseid" for key, _ in parse_qsl(parsed.query))
    )


_NAV_LABELS = {"首页", "章节", "课程", "我的课程", "公告", "更多", "进入课程", "返回", "退出"}
_NON_CHAPTER_PATHS = (
    "/work/", "/mooc2/work", "/exam/", "/homework", "/task", "/notice", "/bbs",
    "visit/interaction",
)


def _non_chapter_url(url: str) -> bool:
    path = urlsplit(url).path.lower().rstrip("/") + "/"
    return any(part in path for part in _NON_CHAPTER_PATHS)


def _unit_id(row: dict[str, Any], frame_index: int, index: int) -> str:
    if row["id"]:
        return row["id"]
    if _http_url(row["href"]):
        return row["href"]
    # Read the arguments without executing the handler.
    match = re.search(r"\(([^()]*)\)", row["onclick"])
    if match and not re.search(r"\bvoid\s*\(", row["onclick"]):
        args = match[1].strip()
        if re.fullmatch(r"""(['"])[^'"]+\1""", args):
            return args[1:-1]
        if args and args not in {"this", "event"}:
            return args
    key = f"{frame_index}:{index}:{row['chapter']}:{row['title']}"
    return "unit-" + sha256(key.encode()).hexdigest()[:16]


def _scopes(page: Any) -> Iterator[Any]:
    yield page
    for frame in getattr(page, "frames", []):
        if frame != page.main_frame and not frame.is_detached():
            yield frame


def _location(scope: Any, frame_index: int, selector: str, index: int) -> dict[str, Any]:
    return {
        "frame_index": frame_index, "frame_url": scope.url,
        "frame_name": scope.name if frame_index else "",
        "selector": selector, "index": index,
    }


def _locate(page: Any, metadata: dict[str, Any]) -> tuple[Any, Any]:
    scopes = list(_scopes(page))
    index = metadata["frame_index"]
    if index:
        # An unrelated iframe can disappear between reading a card and clicking it.
        matches = [frame for frame in scopes[1:]
                   if frame.name == metadata["frame_name"] and frame.url == metadata["frame_url"]]
        scope = matches[0] if len(matches) == 1 else scopes[index]
    else:
        scope = page
    return scope, scope.locator(metadata["selector"]).nth(metadata["index"])


class CourseNavigator:
    def __init__(self, selectors: Optional[SelectorConfig] = None):
        self.selectors = selectors or SelectorConfig()

    def list_courses(self, context_or_page: Any) -> list[CourseInfo]:
        pages = [p for p in getattr(context_or_page, "pages", [context_or_page])
                 if not p.is_closed()]
        selector = ", ".join(self.selectors.course_card_selectors)
        courses: dict[str, CourseInfo] = {}
        seen_urls: set[str] = set()
        for page in pages:
            for frame_index, scope in enumerate(_scopes(page)):
                if not selector:
                    break
                try:
                    cards = scope.locator(selector).evaluate_all(_READ_COURSES)
                except Error:
                    # The home screen can replace the interaction frame while loading.
                    continue
                for index, card in enumerate(cards):
                    title = card["title"]
                    if not title or title in _NAV_LABELS:
                        continue
                    url = next((u for u in card["urls"] if _course_url(u, card=True)), "")
                    if not url and not (card["id"] and card["clickable"] and not card["urls"]):
                        continue
                    key = _course_id(url, card["id"])
                    if key in courses or url in seen_urls:
                        continue
                    if url:
                        seen_urls.add(url)
                    metadata = _location(scope, frame_index, selector, index)
                    metadata["page_url"] = page.url
                    courses[key] = CourseInfo(key, title, url, card["teacher"], metadata)

        # Prefer the full card (including teacher) even if a study tab was opened first.
        for page in pages:
            url = page.url
            if _course_url(url) and url not in seen_urls and not page.is_closed():
                key = _course_id(url)
                if key in courses:
                    continue
                title = page.title().strip()
                if title and title not in _NAV_LABELS:
                    courses[key] = CourseInfo(key, title, url)
        return list(courses.values())

    def _visible_frames(self, page: Any) -> Iterator[tuple[int, Any, bool]]:
        """Keep original _scopes indices so click targets survive frame filtering."""
        allowed = {page.main_frame}
        chapter_selector = ", ".join(self.selectors.chapter_frame_selectors)
        for index, frame in enumerate(_scopes(page)):
            if not index or frame.parent_frame not in allowed or _non_chapter_url(frame.url):
                continue
            try:
                element = frame.frame_element()
                try:
                    if not element.is_visible():
                        continue
                    frame_id, name, chapter = element.evaluate(
                        "(el, css) => [el.id, el.name, !!css && el.matches(css)]",
                        chapter_selector,
                    )
                finally:
                    element.dispose()
            except Error:
                # A tab change can detach an iframe before its owner is inspected.
                continue
            if any(value in self.selectors.excluded_frame_ids for value in (frame_id, name)):
                continue
            allowed.add(frame)
            yield index, frame, chapter

    def _catalog_scopes(self, page: Any) -> tuple[list[tuple[int, Any]], bool]:
        """Return eligible scopes and whether task navigation blocks the catalog."""
        frames = list(self._visible_frames(page))
        chapters = [(i, frame) for i, frame, chapter in frames if chapter]
        if chapters:
            # Even a still-loading chapter frame takes precedence over the shell.
            return chapters, False

        scopes = [(0, page)] + [(i, frame) for i, frame, _ in frames]
        tasks = ", ".join(self.selectors.task_tab_active_selectors)
        if tasks and any(tab.is_visible() for tab in page.locator(tasks).all()):
            if not any(scope.locator("#coursetree:visible, .posCatalog_select:visible").count()
                       for _, scope in scopes):
                return [], True
        if _non_chapter_url(page.url):
            return [], False
        return scopes, False

    def is_on_task_tab(self, page: Any) -> bool:
        try:
            _, on_task_tab = self._catalog_scopes(page)
            return on_task_tab
        except Error:
            return False

    def find_chapter_page(
        self,
        context_or_page: Any,
        completed_ids: Optional[set[str]] = None,
    ) -> ChapterPageMatch:
        task_match = None
        for page in reversed(getattr(context_or_page, "pages", [context_or_page])):
            try:
                if page.is_closed():
                    continue
                units = self.scan_units(page, completed_ids)
                if units:
                    return ChapterPageMatch(
                        found=True, page=page, page_url=page.url, page_title=page.title(),
                        units=units, reason="已定位课程「章节」目录",
                    )
                if task_match is None and self.is_on_task_tab(page):
                    task_match = ChapterPageMatch(
                        found=False, page=page, page_url=page.url, page_title=page.title(),
                        on_task_tab=True,
                        reason="当前停留在课程「任务/作业」页，请在 Edge 中点击左侧「章节」进入章节目录页后再按回车扫描",
                    )
            except Error:
                # A tab may close or navigate while the context is being scanned.
                continue
        return task_match or ChapterPageMatch(
            found=False,
            reason="未在当前 Edge 标签页中检测到课程「章节」目录，请先在 Edge 中打开目标课程并进入「章节」页面",
        )

    def open_course_chapters(self, page: Any, course: CourseInfo) -> Any:
        context = getattr(page, "context", None)
        before = list(getattr(context, "pages", []))
        if _http_url(course.url):
            self.open_course(page, course.url)
        elif "selector" in course.metadata:
            page = next((p for p in before if p.url == course.metadata["page_url"]), page)
            _, card = _locate(page, course.metadata)
            if not card.get_attribute("onclick") and not card.get_attribute("href"):
                card = card.locator("[onclick], a[href^='javascript:']").first
            card.click(timeout=5000)

        # A card or the chapter tab can open a popup asynchronously.
        clicked = False
        for _ in range(16):
            new_pages = [p for p in getattr(context, "pages", []) if p not in before]
            if new_pages:
                page = new_pages[-1]
                before.extend(new_pages)
                clicked = False
            try:
                # scan_units applies the task-tab guard on every poll, even if the
                # course URL stays unchanged throughout the switch.
                if self.scan_units(page):
                    return page
                if not clicked:
                    clicked = self._click_chapter_tab(page)
            except Error:
                # Navigation may destroy the execution context between probes.
                pass
            page.wait_for_timeout(125)
        return page

    def _click_chapter_tab(self, page: Any) -> bool:
        text_tab = ":is(a, li, button, [role=tab], [role=menuitem], [onclick]):has-text('章节')"
        for scope in [page, *(frame for _, frame, _ in self._visible_frames(page))]:
            for selector in [*self.selectors.chapter_tab_selectors, text_tab]:
                for tab in scope.locator(selector).all():
                    if tab.is_visible():
                        tab.click(timeout=2000)
                        return True
        return False

    def open_course(self, page: Any, course_url: str) -> None:
        try:
            page.goto(course_url, wait_until="domcontentloaded")
        except TypeError:
            page.goto(course_url)

    def scan_units(
        self,
        page: Any,
        completed_ids: Optional[set[str]] = None,
    ) -> list[TaskUnit]:
        checkpoint = completed_ids or set()
        selector = ", ".join(self.selectors.chapter_item_selectors)
        if not selector:
            return []
        badges = {
            "finished": ", ".join(self.selectors.finished_badge_selectors),
            "unfinished": ", ".join(self.selectors.unfinished_badge_selectors),
            "clicks": self.selectors.chapter_click_selectors,
        }
        units: dict[str, TaskUnit] = {}
        scopes, _ = self._catalog_scopes(page)
        for frame_index, scope in scopes:
            try:
                rows = scope.locator(selector).evaluate_all(_READ_CATALOG, badges)
            except Exception:
                if frame_index and scope.is_detached():
                    continue
                raise
            for index, row in enumerate(rows):
                if row is None:
                    continue
                unit_id = _unit_id(row, frame_index, index)
                if unit_id in units:
                    continue
                title = row["title"] or unit_id
                kind = _task_kind(row)
                metadata = _location(scope, frame_index, selector, index)
                metadata["click_selector"] = row["clickSelector"]
                if kind is not None:
                    metadata["task_kind"] = kind.value
                if row["newTab"]:
                    metadata["new_tab"] = True
                units[unit_id] = TaskUnit(
                    unit_id=unit_id,
                    title=title,
                    chapter_title=row["chapter"],
                    url=row["href"] if _http_url(row["href"]) else "",
                    completed=unit_id in checkpoint or row["completed"],
                    has_video=kind is not TaskKind.OTHER,
                    order_key=parse_chapter_order(title, len(units)),
                    unfinished_count=row["count"],
                    metadata=metadata,
                )
        return list(units.values())

    def find_next_unit(
        self,
        units: list[TaskUnit],
        completed_ids: Optional[set[str]] = None,
    ) -> Optional[TaskUnit]:
        checkpoint = completed_ids or set()
        eligible = ((unit.order_key or (10**9, i), i, unit) for i, unit in enumerate(units)
                    if not unit.completed and unit.has_video and unit.unit_id not in checkpoint)
        return min(eligible, default=((), -1, None))[2]

    def navigate_to_unit(self, page: Any, unit: TaskUnit) -> bool:
        try:
            if _http_url(unit.url) and not unit.metadata.get("new_tab"):
                self.open_course(page, unit.url)
                return True

            # Re-resolve after a rerender so a stale index cannot select a sibling.
            candidates = self.scan_units(page)
            target = next((item for item in candidates if item.unit_id == unit.unit_id), None)
            if target is None:
                matches = [item for item in candidates if item.title == unit.title]
                if len(matches) != 1:
                    return False
                target = matches[0]
            scope, row = _locate(page, target.metadata)
            selector = target.metadata.get("click_selector")
            action = row.locator(selector).first if selector else row
            return self._click_unit(page, scope, row, action, target.unit_id)
        except Exception:
            return False

    def _click_unit(self, page: Any, scope: Any, row: Any, action: Any, unit_id: str) -> bool:
        # AJAX can leave the top URL unchanged and reload the same iframe URL.
        state = r"""([row], id) => {
            if (!row) return {};
            const active = '.active, .current, .selected, .cur, .on, .posCatalog_active, ' +
                '[aria-selected="true"], [aria-current="true"], [aria-current="page"]';
            return {selected: row.matches(active) || !!row.querySelector(active) ||
                    document.body.dataset.selected === id, text: row.textContent};
        }"""
        before = row.evaluate_all(state, unit_id) if hasattr(row, "evaluate_all") else None
        if not isinstance(before, dict):
            action.click(timeout=5000)
            return True

        # The sidebar can live in a different frame from the main content.
        selector = ", ".join([
            "iframe#iframe", *self.selectors.ppt_iframe_selectors,
            "a[href*='/work/']", "a[href*='/task/']", "a[href*='/exam/']",
        ])
        roots = [page] if scope is page else [page, scope]

        def content_sources() -> set[tuple[int, str]]:
            return {
                (index, source)
                for index, root in enumerate(roots)
                for source in root.locator(selector).evaluate_all(
                    "nodes => nodes.map(n => n.getAttribute('src') || n.getAttribute('href'))"
                ) if source
            }

        sources = content_sources()
        url = page.url
        navigated = []
        popups = []
        on_navigation = navigated.append
        on_popup = popups.append
        page.on("framenavigated", on_navigation)
        page.on("popup", on_popup)
        try:
            action.click(timeout=5000)
            for _ in range(12):
                if popups or page.url != url or any(
                    f in (scope, page.main_frame) or f.name == "iframe" or "video" in f.url
                    or re.search(r"/modules/(pdf|ppt)", f.url, re.I)
                    for f in navigated
                ):
                    return True
                try:
                    if content_sources() - sources:
                        return True
                    after = row.evaluate_all(state, unit_id)
                except Error:
                    # A navigation event can arrive during the DOM probe.
                    after = {}
                if after.get("selected") or (after and after["text"] != before.get("text")):
                    return True
                page.wait_for_timeout(125)
            return False
        finally:
            page.remove_listener("popup", on_popup)
            page.remove_listener("framenavigated", on_navigation)
