"""Frozen shared contracts for xuexitong-helper.

Owned solely by the coordinator (gemini-lead).
Parallel implementation slices MUST import these types and MUST NOT modify this file.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, runtime_checkable


class RunnerState(str, Enum):
    """Lifecycle states for the course playback state machine."""

    INIT = "init"
    LOGIN_REQUIRED = "login_required"
    SCANNING = "scanning"
    PLAYING = "playing"
    WAITING_HUMAN = "waiting_human"
    NEXT_UNIT = "next_unit"
    COMPLETED = "completed"
    ERROR = "error"


class AuthAlertKind(str, Enum):
    """Non-login authentication / verification triggers requiring human action."""

    CAPTCHA = "captcha"
    FACE_VERIFY = "face_verify"
    POPUP_QUIZ = "popup_quiz"
    SESSION_EXPIRED = "session_expired"
    UNKNOWN_VERIFY = "unknown_verify"


class TaskKind(str, Enum):
    """Supported vs skippable task types inside a course chapter."""

    VIDEO = "video"
    PPT = "ppt"
    OTHER = "other"


@dataclass
class AppConfig:
    """Runtime configuration for the playback assistant."""

    course_url: str = "https://i.chaoxing.com/"
    profile_dir: str = "./.browser-profile"
    browser_channel: str = "msedge"
    headless: bool = False
    target_speed: float = 2.0
    muted: bool = True
    poll_interval_sec: float = 3.0
    stall_timeout_sec: float = 25.0
    human_wait_poll_sec: float = 2.0
    alert_cooldown_sec: float = 30.0
    enable_sound_alert: bool = True
    enable_desktop_toast: bool = True
    state_file: str = "./.xuexitong_state.json"
    selectors_file: Optional[str] = None
    interactive: bool = True
    keep_browser_open: bool = True
    preserve_user_speed: bool = True
    cdp_port: Optional[int] = None
    browser_executable: Optional[str] = None


@dataclass
class SelectorConfig:
    """Centralized DOM selector configuration with safe defaults for Chaoxing."""

    login_url_patterns: list[str] = field(
        default_factory=lambda: [
            "passport2.chaoxing.com/login",
            "passport2.chaoxing.com/mlogin",
            "passport2.chaoxing.com/fanyalogin",
        ]
    )
    login_dom_selectors: list[str] = field(
        default_factory=lambda: [
            "input#phone",
            "input#pwd",
            "button#loginBtn",
            "form[action*='login']",
        ]
    )
    logged_in_dom_selectors: list[str] = field(
        default_factory=lambda: [
            ".user-info",
            ".personalName",
            ".chapter_item",
            ".posCatalog_select",
            "#coursetree",
            "iframe#frame_content",
        ]
    )
    course_card_selectors: list[str] = field(
        default_factory=lambda: [
            ".course-list .course",
            ".course-info",
            "li.course",
            "[data-course-id]",
            "a[href*='mycourse/studentcourse']",
            "a[href*='mooc2-ans/mycourse']",
            "a[href*='mycourse/stu']",
        ]
    )
    chapter_tab_selectors: list[str] = field(
        default_factory=lambda: [
            "li[dataname='zj'] a",
            "li[dataname='zj']",
            "a[title='章节']",
            "[data-tab='chapters']",
            "a[href*='studentcourse']",
        ]
    )
    chapter_frame_selectors: list[str] = field(
        default_factory=lambda: [
            "iframe#frame_content-zj",
            "iframe[src*='studentcourse']",
            "iframe[src*='mooc2-ans/mycourse/studentcourse']",
        ]
    )
    excluded_frame_ids: list[str] = field(
        default_factory=lambda: [
            "frame_content-rw",
            "frame_content-zy",
            "frame_content-ks",
            "frame_content-tz",
            "frame_content-tl",
            "frame_content-hd",
        ]
    )
    task_tab_active_selectors: list[str] = field(
        default_factory=lambda: [
            "li[dataname='rw'].curNav",
            "li[dataname='hd'].curNav",
            "li[dataname='zy'].curNav",
            "li[dataname='rw'].active",
            "iframe#frame_content-rw",
            "iframe#frame_content-zy",
        ]
    )
    chapter_item_selectors: list[str] = field(
        default_factory=lambda: [
            ".posCatalog_select",
            ".posCatalog_level > div",
            "li[id^='cur']",
            ".chapter_item",
            ".catalog_level li",
            ".chapter_unit .catalog_title",
            ".ncells h4 a",
            ".catalog_level a",
            "[data-unit-id]",
        ]
    )
    chapter_click_selectors: list[str] = field(
        default_factory=lambda: [
            ".posCatalog_name",
            ".catalog_name",
            "a[href]",
            "[onclick]",
            ".chapter_name",
        ]
    )
    unfinished_badge_selectors: list[str] = field(
        default_factory=lambda: [
            ".orangeNew",
            ".icon_orange",
            ".jobUnfinishCount",
            ".catalog_points_wi",
            "[data-completed='false']",
        ]
    )
    finished_badge_selectors: list[str] = field(
        default_factory=lambda: [
            ".icon_Completed",
            ".ans-job-finished",
            ".catalog_points_yi",
            "[data-completed='true']",
        ]
    )
    video_iframe_selectors: list[str] = field(
        default_factory=lambda: [
            "iframe[src*='ananas/modules/video']",
            "iframe.ans-insertvideo-online",
            "iframe#iframe",
            "iframe",
        ]
    )
    ppt_iframe_selectors: list[str] = field(
        default_factory=lambda: [
            "iframe[src*='ananas/modules/pdf']",
            "iframe[src*='ananas/modules/ppt']",
            "iframe[src*='modules/pdf']",
            "iframe[src*='modules/ppt']",
            "iframe.ans-insertdoc-online",
        ]
    )
    ppt_scroll_selectors: list[str] = field(
        default_factory=lambda: [
            "#panView",
            ".panView",
            ".mkeRcdc",
            ".img-list",
            ".pdf-viewer",
            "#viewerContainer",
        ]
    )
    ppt_next_page_selectors: list[str] = field(
        default_factory=lambda: [
            ".nextBtn",
            ".next-page",
            "button[title*='下一页']",
            "a[title*='下一页']",
            "[data-role='ppt-next']",
        ]
    )
    play_button_selectors: list[str] = field(
        default_factory=lambda: [
            "button.vjs-big-play-button",
            ".vjs-play-control.vjs-paused",
            "button[title*='播放']",
            "[aria-label*='Play']",
        ]
    )
    speed_menu_selectors: list[str] = field(
        default_factory=lambda: [
            ".vjs-playback-rate",
            ".vjs-playback-rate .vjs-menu-button",
            "button[title*='倍速']",
            "[data-role='speed-menu']",
        ]
    )
    speed_option_selectors: list[str] = field(
        default_factory=lambda: [
            ".vjs-playback-rate .vjs-menu-item",
            ".vjs-menu-content li",
            "[data-speed]",
            "button[data-rate]",
        ]
    )
    captcha_selectors: list[str] = field(
        default_factory=lambda: [
            ".cx_captcha",
            "#captcha",
            ".nc_wrapper",
            ".geetest_panel",
            ".yidun_popup",
            "img[src*='captcha']",
            "img[src*='verifyCode']",
            "[data-auth-kind='captcha']",
        ]
    )
    face_verify_selectors: list[str] = field(
        default_factory=lambda: [
            ".face-verify",
            "#faceVerifyModal",
            "[class*='faceVerify']",
            "[class*='face-recognition']",
            "[data-auth-kind='face_verify']",
        ]
    )
    popup_quiz_selectors: list[str] = field(
        default_factory=lambda: [
            ".ans-videoquiz",
            ".tkTopic",
            "#videoquiz",
            "[data-auth-kind='popup_quiz']",
        ]
    )
    generic_verify_selectors: list[str] = field(
        default_factory=lambda: [
            ".security-verify",
            ".verify-modal",
            "[data-auth-kind='unknown_verify']",
        ]
    )


def load_selectors(path: Optional[str] = None) -> SelectorConfig:
    """Load default SelectorConfig and optionally merge JSON overrides."""
    config = SelectorConfig()
    if not path:
        return config
    override_path = Path(path)
    if not override_path.exists():
        raise FileNotFoundError(f"Selectors file not found: {override_path}")
    raw = json.loads(override_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Selectors JSON root must be an object")
    valid_fields = set(asdict(config).keys())
    for key, value in raw.items():
        if key in valid_fields and isinstance(value, list):
            setattr(config, key, [str(item) for item in value])
    return config


@dataclass
class CourseInfo:
    """A selectable course discovered from Chaoxing home or open tabs."""

    course_id: str
    title: str
    url: str
    teacher: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class VideoTask:
    """A single video task frame within a chapter page."""

    task_id: str
    frame: Any
    completed: bool = False
    index: int = 0
    title: str = ""


@dataclass
class PptTask:
    """A single PPT/PDF document task frame within a chapter page."""

    task_id: str
    frame: Any
    completed: bool = False
    index: int = 0
    title: str = ""


@dataclass
class PptCompletionResult:
    """Outcome of scrolling/advancing a PPT/PDF viewer to the bottom."""

    completed: bool
    scrolled_to_bottom: bool = False
    pages_advanced: int = 0
    error: Optional[str] = None


@dataclass
class TaskUnit:
    """A single navigable video chapter/unit within a course."""

    unit_id: str
    title: str
    chapter_title: str = ""
    url: str = ""
    completed: bool = False
    has_video: bool = True
    order_key: tuple[int, ...] = ()
    unfinished_count: Optional[int] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class PlaybackStatus:
    """Snapshot of the active video player state."""

    is_playing: bool
    ended: bool
    current_time: float
    duration: float
    playback_rate: float
    muted: bool
    speed_applied: bool = False
    stalled: bool = False
    error: Optional[str] = None


@dataclass
class AuthAlertEvent:
    """Non-login authentication/verification event detected during playback."""

    kind: AuthAlertKind
    title: str
    message: str
    course_title: str = ""
    unit_title: str = ""
    page_url: str = ""
    detected_at: str = ""
    fingerprint: str = ""


@dataclass
class NotifyResult:
    """Result returned by a Notifier implementation."""

    sent: bool
    channels: list[str] = field(default_factory=list)
    suppressed_by_cooldown: bool = False
    error: Optional[str] = None


@dataclass
class RunCheckpoint:
    """Persisted progress checkpoint for resuming playback across restarts."""

    course_url: str
    completed_unit_ids: list[str] = field(default_factory=list)
    skipped_unit_ids: list[str] = field(default_factory=list)
    last_unit_id: Optional[str] = None
    last_state: str = RunnerState.INIT.value
    updated_at: str = ""


@dataclass
class BrowserSession:
    """Browser connection wrapper supporting detached keep-open Edge sessions."""

    context: Optional[Any] = None
    browser: Optional[Any] = None
    process: Optional[Any] = None
    cdp_url: Optional[str] = None
    detached: bool = False
    reused_existing: bool = False


@dataclass
class DetectedVideoSession:
    """Result of scanning open browser tabs for an active playing video."""

    is_ready: bool
    page: Optional[Any] = None
    frame: Optional[Any] = None
    page_url: str = ""
    page_title: str = ""
    status: Optional[PlaybackStatus] = None
    reason: str = ""


@dataclass
class ChapterPageMatch:
    """Result of locating an authentic course Chapters (章节) page across open tabs."""

    found: bool
    page: Optional[Any] = None
    page_url: str = ""
    page_title: str = ""
    units: list[TaskUnit] = field(default_factory=list)
    on_task_tab: bool = False
    reason: str = ""


@runtime_checkable
class AuthManagerProtocol(Protocol):
    """Manages persistent browser profile, detached CDP Edge, and manual login."""

    def launch_context(self, playwright: Any, config: AppConfig) -> Any: ...

    def start_detached_browser(self, config: AppConfig) -> BrowserSession: ...

    def attach_detached_session(
        self, playwright: Any, session: BrowserSession
    ) -> BrowserSession: ...

    def launch_detached_session(
        self, playwright: Any, config: AppConfig
    ) -> BrowserSession: ...

    def disconnect_session(self, session: BrowserSession) -> None: ...

    def is_logged_in(self, page: Any) -> bool: ...

    def ensure_logged_in(
        self,
        page: Any,
        config: AppConfig,
        prompt_fn: Optional[Callable[[str], None]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        timeout_sec: float = 600.0,
    ) -> bool: ...


@runtime_checkable
class CourseNavigatorProtocol(Protocol):
    """Discovers courses, locates authentic Chapters pages, and navigates between units."""

    def list_courses(self, context_or_page: Any) -> list[CourseInfo]: ...

    def is_on_task_tab(self, page: Any) -> bool: ...

    def find_chapter_page(
        self,
        context_or_page: Any,
        completed_ids: Optional[set[str]] = None,
    ) -> ChapterPageMatch: ...

    def open_course_chapters(self, page: Any, course: CourseInfo) -> Any: ...

    def open_course(self, page: Any, course_url: str) -> None: ...

    def scan_units(
        self,
        page: Any,
        completed_ids: Optional[set[str]] = None,
    ) -> list[TaskUnit]: ...

    def find_next_unit(
        self,
        units: list[TaskUnit],
        completed_ids: Optional[set[str]] = None,
    ) -> Optional[TaskUnit]: ...

    def navigate_to_unit(self, page: Any, unit: TaskUnit) -> bool: ...


@runtime_checkable
class PlayerControllerProtocol(Protocol):
    """Controls real video playback, mute, speed selection, multi-video tasks, and stall recovery."""

    def locate_video_frame(self, page: Any) -> Optional[Any]: ...

    def list_video_tasks(self, page: Any) -> list[VideoTask]: ...

    def locate_unfinished_video_frame(
        self,
        page: Any,
        completed_task_ids: Optional[set[str]] = None,
    ) -> Optional[VideoTask]: ...

    def list_ppt_tasks(self, page: Any) -> list[PptTask]: ...

    def locate_unfinished_ppt_task(
        self,
        page: Any,
        completed_task_ids: Optional[set[str]] = None,
    ) -> Optional[PptTask]: ...

    def complete_ppt_task(
        self,
        page: Any,
        task: PptTask,
        *,
        sleep_fn: Optional[Callable[[float], None]] = None,
        max_steps: int = 120,
    ) -> PptCompletionResult: ...

    def get_available_speeds(
        self,
        page: Any,
        frame: Optional[Any] = None,
    ) -> list[float]: ...

    def find_active_video_session(
        self, context_or_pages: Any
    ) -> DetectedVideoSession: ...

    def ensure_playing_and_speed(
        self,
        page: Any,
        target_speed: float = 2.0,
        muted: bool = True,
    ) -> PlaybackStatus: ...

    def ensure_video_task_playing(
        self,
        page: Any,
        task: VideoTask,
        target_speed: float = 2.0,
        muted: bool = True,
    ) -> PlaybackStatus: ...

    def read_status(self, page: Any) -> PlaybackStatus: ...

    def read_video_task_status(self, page: Any, task: VideoTask) -> PlaybackStatus: ...

    def enforce_speed(
        self,
        frame: Any,
        target_speed: float = 2.0,
    ) -> tuple[bool, float]: ...

    def recover_if_stalled(
        self,
        page: Any,
        status: PlaybackStatus,
        stall_seconds: float,
        stall_timeout_sec: float,
        target_speed: float = 2.0,
        muted: bool = True,
    ) -> bool: ...


@runtime_checkable
class GuardDetectorProtocol(Protocol):
    """Detects non-login authentication/verification prompts without bypassing them."""

    def detect_non_login_auth(
        self,
        page: Any,
        *,
        is_initial_login_phase: bool = False,
        course_title: str = "",
        unit_title: str = "",
    ) -> Optional[AuthAlertEvent]: ...

    def is_auth_cleared(self, page: Any, event: AuthAlertEvent) -> bool: ...


@runtime_checkable
class NotifierProtocol(Protocol):
    """Dispatches local alerts when non-login authentication is required."""

    def notify_auth_required(self, event: AuthAlertEvent) -> NotifyResult: ...

    def notify_info(self, title: str, message: str) -> NotifyResult: ...
