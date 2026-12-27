"""Read the course catalog in DOM order and follow ordinary links or clicks."""

from __future__ import annotations

import re
from hashlib import sha256
from typing import Any, Iterator, Optional
from urllib.parse import urlsplit

from .contracts import SelectorConfig, TaskUnit


# Read a frame in one trip. A CSS union returns a node once, in document order,
# even when several chapter selectors match it.
_READ_CATALOG = r"""
(items, {finished, unfinished}) => {
  const links = new Set();
  return items.map(item => {
    // A catalog row and its anchor can both match. Keep the outer row for
    // sibling badges but click the actual anchor when it owns the action.
    if (links.has(item)) return null;
    const link = item.matches('a') ? item : item.querySelector('a');
    if (link) links.add(link);
    const attr = name => item.getAttribute(name) || link?.getAttribute(name) || '';
    const has = selector => !!selector && (item.matches(selector) || !!item.querySelector(selector));
    const chapter = item.closest('[data-chapter-title], .chapter, .catalog_level, .ncells');
    const chapterTitle = chapter?.getAttribute('data-chapter-title') ||
        chapter?.querySelector('.chapter-title, .chapter_title, h2, h3')?.textContent || '';
    const href = attr('href').trim();
    const video = attr('data-has-video') || attr('data-video');
    const type = attr('data-type') || attr('data-task-type');
    const title = attr('data-title') || attr('title') ||
        item.querySelector('.title, .chapter_name, .posCatalog_name')?.textContent ||
        link?.textContent || item.textContent;
    let url = '';
    if (href && !href.startsWith('#') && !/^javascript:/i.test(href)) {
        try { url = new URL(href, item.baseURI).href; } catch { /* use click */ }
    }
    return {
        id: attr('data-unit-id') || attr('id'),
        title: title.trim(),
        chapter: chapterTitle.trim(),
        href: url,
        clickLink: !!link && item !== link && !item.hasAttribute('onclick'),
        onclick: attr('onclick') || (/^javascript:/i.test(href) ? href : ''),
        completed: has(finished) && !has(unfinished),
        video: video ? !/^(false|0|no)$/i.test(video) :
            !/^(quiz|exam|homework|document|pdf|text|audio|reading)$/i.test(type)
    };
  });
}
"""


def _http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except ValueError:
        return False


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
        if args:
            return args
    key = f"{frame_index}:{index}:{row['chapter']}:{row['title']}"
    return "unit-" + sha256(key.encode()).hexdigest()[:16]


def _scopes(page: Any) -> Iterator[Any]:
    yield page
    for frame in page.frames:
        if frame != page.main_frame:
            yield frame


class CourseNavigator:
    def __init__(self, selectors: Optional[SelectorConfig] = None):
        self.selectors = selectors or SelectorConfig()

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
        }
        units: dict[str, TaskUnit] = {}
        for frame_index, scope in enumerate(_scopes(page)):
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
                units[unit_id] = TaskUnit(
                    unit_id=unit_id,
                    title=row["title"] or unit_id,
                    chapter_title=row["chapter"],
                    url=row["href"] if _http_url(row["href"]) else "",
                    completed=unit_id in checkpoint or row["completed"],
                    has_video=row["video"],
                    metadata={
                        "frame_index": frame_index,
                        "selector": selector,
                        "index": index,
                        "click_link": row["clickLink"],
                    },
                )
        return list(units.values())

    def find_next_unit(
        self,
        units: list[TaskUnit],
        completed_ids: Optional[set[str]] = None,
    ) -> Optional[TaskUnit]:
        checkpoint = completed_ids or set()
        for unit in units:
            if not unit.completed and unit.has_video and unit.unit_id not in checkpoint:
                return unit
        return None

    def navigate_to_unit(self, page: Any, unit: TaskUnit) -> bool:
        try:
            if _http_url(unit.url):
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
            metadata = target.metadata
            scope = list(_scopes(page))[metadata["frame_index"]]
            item = scope.locator(metadata["selector"]).nth(metadata["index"])
            if metadata["click_link"]:
                item = item.locator("a").first
            item.click(timeout=5000)
            return True
        except Exception:
            return False
