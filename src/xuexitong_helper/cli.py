"""Command-line configuration and lazy assembly of the playback assistant."""

from __future__ import annotations

import argparse
import math
import sys
from typing import Optional

from .contracts import AppConfig, AuthAlertEvent, AuthAlertKind, RunnerState, load_selectors
from .runner import CourseRunner


def _speed(value: str) -> float:
    speed = float(value)
    if not 0.5 <= speed <= 2.0:
        raise argparse.ArgumentTypeError("倍速必须在 0.5 到 2.0 之间")
    return speed


def _seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("秒数必须为非负有限值")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    defaults = AppConfig()
    parser = argparse.ArgumentParser(
        prog="xuexitong-helper",
        description=(
            "在 Edge 中进入学习通课程的「章节」页后按回车扫描。仅处理视频和 PPT，"
            "按章节顺序连续播放视频、自动滚动 PPT 至底部，自动跳过答题、写作等其他任务。"
            "首次播放视频时选择倍速，遇到认证时提醒人工处理。"
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--course-url", default=defaults.course_url, help="课程目录网址")
    parser.add_argument("--speed", type=_speed, help="锁定播放倍速，省略时在交互模式中选择，回车使用最高可用倍速")
    parser.add_argument(
        "--non-interactive", dest="interactive", action="store_false", help="自动扫描课程目录",
    )
    parser.add_argument(
        "--close-on-exit", dest="keep_browser_open", action="store_false", help="退出时关闭浏览器",
    )
    parser.add_argument("--cdp-port", type=int, help="浏览器 CDP 端口")
    parser.add_argument("--browser-path", help="Edge 或 Chrome 可执行文件路径")
    parser.add_argument("--unmute", action="store_true", help="取消视频静音")
    parser.add_argument("--profile-dir", default=defaults.profile_dir, help="浏览器用户目录")
    parser.add_argument(
        "--browser", choices=("msedge", "chrome", "chromium"),
        default=defaults.browser_channel, help="浏览器",
    )
    parser.add_argument("--state-file", default=defaults.state_file, help="播放进度文件")
    parser.add_argument("--selectors-file", help="自定义选择器 JSON 文件")
    parser.add_argument(
        "--poll-interval", type=_seconds, default=defaults.poll_interval_sec,
        help="播放巡检间隔（秒）",
    )
    parser.add_argument(
        "--stall-timeout", type=_seconds, default=defaults.stall_timeout_sec,
        help="卡顿恢复阈值（秒）",
    )
    parser.add_argument(
        "--alert-cooldown", type=_seconds, default=defaults.alert_cooldown_sec,
        help="重复提醒冷却时间（秒）",
    )
    parser.add_argument("--no-toast", action="store_true", help="关闭桌面通知")
    parser.add_argument("--no-sound", action="store_true", help="关闭提示音")
    parser.add_argument("--test-notify", action="store_true", help="仅测试认证提醒并退出")
    return parser


def parse_config(argv: Optional[list[str]] = None) -> tuple[AppConfig, argparse.Namespace]:
    args = build_parser().parse_args(argv)
    config = AppConfig(
        course_url=args.course_url,
        target_speed=AppConfig().target_speed if args.speed is None else args.speed,
        preserve_user_speed=args.speed is None,
        interactive=args.interactive,
        keep_browser_open=args.keep_browser_open,
        cdp_port=args.cdp_port,
        browser_executable=args.browser_path,
        muted=not args.unmute,
        profile_dir=args.profile_dir,
        browser_channel=args.browser,
        state_file=args.state_file,
        selectors_file=args.selectors_file,
        poll_interval_sec=args.poll_interval,
        stall_timeout_sec=args.stall_timeout,
        alert_cooldown_sec=args.alert_cooldown,
        enable_desktop_toast=not args.no_toast,
        enable_sound_alert=not args.no_sound,
    )
    return config, args


def main(argv: Optional[list[str]] = None) -> int:
    try:
        config, args = parse_config(argv)
        from .notifier import WindowsNotifier

        notifier = WindowsNotifier(
            enable_desktop_toast=config.enable_desktop_toast,
            enable_sound_alert=config.enable_sound_alert,
            cooldown_sec=config.alert_cooldown_sec,
        )
        if args.test_notify:
            result = notifier.notify_auth_required(
                AuthAlertEvent(
                    kind=AuthAlertKind.UNKNOWN_VERIFY,
                    title="学习通认证提醒测试",
                    message="这是一条测试通知，无需进行认证。",
                )
            )
            if result.error:
                print(result.error, file=sys.stderr)
            if not result.sent:
                if not result.error:
                    print("未发送测试通知", file=sys.stderr)
                return 1
            return 0

        from .auth_profile import AuthManager
        from .course_navigator import CourseNavigator
        from .guard_detector import GuardDetector
        from .player_controller import PlayerController

        selectors = load_selectors(config.selectors_file)
        runner = CourseRunner(
            config=config,
            auth=AuthManager(selectors=selectors),
            navigator=CourseNavigator(selectors=selectors),
            player=PlayerController(selectors=selectors),
            guard=GuardDetector(selectors=selectors),
            notifier=notifier,
            log_fn=print,
        )
        state = runner.run()
        return 0 if state in (RunnerState.COMPLETED, RunnerState.INIT) else 1
    except KeyboardInterrupt:
        print("已停止脚本，Edge 窗口保持打开。")
        return 130
    except Exception as exc:
        print(f"运行失败：{exc}", file=sys.stderr)
        return 1
