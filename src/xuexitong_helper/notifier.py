"""Console, sound and Windows tray notifications with per-event cooldown."""

from __future__ import annotations

import base64
import re
import subprocess
import time
from typing import Any, Callable, Optional

from .contracts import AuthAlertEvent, NotifyResult


def _ps_literal(text: str) -> str:
    # PowerShell also treats typographic single quotes as string delimiters.
    escaped = re.sub(r"['\u2018-\u201b]", lambda match: match[0] * 2, text.replace("\0", ""))
    return f"'{escaped}'"


def build_balloon_ps_script(title: str, message: str, duration_ms: int = 8000) -> str:
    """Build a self-contained script, keeping the tray icon alive for the balloon."""
    duration = max(1, int(duration_ms))
    return f"""$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$icon = New-Object System.Windows.Forms.NotifyIcon
try {{
    $icon.Icon = [System.Drawing.SystemIcons]::Information
    $icon.BalloonTipTitle = {_ps_literal(title)}
    $icon.BalloonTipText = {_ps_literal(message)}
    $icon.Visible = $true
    $icon.ShowBalloonTip({duration})
    Start-Sleep -Milliseconds {duration}
}} finally {{
    $icon.Visible = $false
    $icon.Dispose()
}}
"""


def _beep() -> None:
    import winsound

    try:
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except (RuntimeError, OSError):
        winsound.Beep(880, 300)


class WindowsNotifier:
    def __init__(
        self,
        *,
        enable_desktop_toast: bool = True,
        enable_sound_alert: bool = True,
        cooldown_sec: float = 30.0,
        clock_fn: Optional[Callable[[], float]] = None,
        runner_fn: Optional[Callable[..., Any]] = None,
        beep_fn: Optional[Callable[[], None]] = None,
        print_fn: Optional[Callable[[str], None]] = None,
    ):
        self.enable_desktop_toast = enable_desktop_toast
        self.enable_sound_alert = enable_sound_alert
        self.cooldown_sec = cooldown_sec
        self._clock = clock_fn or time.monotonic
        self._run = runner_fn or subprocess.run
        self._beep = beep_fn or _beep
        self._print = print_fn or print
        self._last_sent: dict[str, float] = {}

    def notify_auth_required(self, event: AuthAlertEvent) -> NotifyResult:
        key = event.fingerprint or f"{event.kind.value}:{event.page_url}"
        now = self._clock()
        self._last_sent = {
            fingerprint: sent_at
            for fingerprint, sent_at in self._last_sent.items()
            if now - sent_at < self.cooldown_sec
        }
        if key in self._last_sent:
            return NotifyResult(sent=False, suppressed_by_cooldown=True)
        result = self._notify(event.title, event.message, "需要人工处理")
        if result.sent:
            self._last_sent[key] = now
        return result

    def notify_info(self, title: str, message: str) -> NotifyResult:
        return self._notify(title, message, "学习提醒")

    def _show_balloon(self, title: str, message: str) -> None:
        script = build_balloon_ps_script(title, message)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        self._run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle",
                "Hidden", "-EncodedCommand", encoded,
            ],
            check=True,
            timeout=15,
            capture_output=True,
        )

    def _notify(self, title: str, message: str, label: str) -> NotifyResult:
        banner = f"\n{'=' * 48}\n【{label}】{title}\n{message}\n{'=' * 48}"
        channels = []
        errors = []

        def send(channel: str, action: Callable[[], None]) -> None:
            try:
                action()
            except Exception as exc:
                # Failure in one platform adapter must not prevent the other alerts.
                errors.append(f"{channel}: {exc}")
            else:
                channels.append(channel)

        send("console", lambda: self._print(banner))
        if self.enable_sound_alert:
            send("sound", self._beep)
        if self.enable_desktop_toast:
            send("desktop", lambda: self._show_balloon(title, message))
        return NotifyResult(sent=bool(channels), channels=channels, error="; ".join(errors) or None)
