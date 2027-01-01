"""Cross-platform non-blocking desktop notifications for background worker job completions."""

from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
from xml.sax.saxutils import escape as xml_escape

from sift.logging_utils import log_event
from sift.models import DispatchJobRecord

logger = logging.getLogger("sift.notifications")

# Built-in Windows PowerShell AUMID ensures Windows 11 displays Toast banners without a Start Menu shortcut.
_WIN_POWERSHELL_AUMID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)


def send_desktop_notification(title: str, body: str, timeout_seconds: int = 5) -> bool:
    """Send a best-effort native OS desktop notification (never raises on failure)."""
    if os.environ.get("SIFT_DISABLE_NOTIFICATIONS") == "1":
        return False

    clean_title = " ".join(title.split())[:120]
    clean_body = " ".join(body.split())[:260]
    system = platform.system().lower()

    try:
        if system == "windows":
            t_xml = xml_escape(clean_title)
            b_xml = xml_escape(clean_body)
            ps_script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
                f'$xml = "<toast><visual><binding template=\'ToastGeneric\'><text>{t_xml}</text><text>{b_xml}</text></binding></visual></toast>"; '
                "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; "
                "$doc.LoadXml($xml); "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($doc); "
                f'[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("{_WIN_POWERSHELL_AUMID}").Show($toast)'
            )
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                capture_output=True,
                text=True,
                shell=False,
                timeout=timeout_seconds,
                creationflags=creationflags,
            )
            return res.returncode == 0

        if system == "linux":
            notify_bin = shutil.which("notify-send")
            if not notify_bin:
                return False
            res = subprocess.run(
                [notify_bin, "-a", "Sift", clean_title, clean_body],
                capture_output=True,
                text=True,
                shell=False,
                timeout=timeout_seconds,
            )
            return res.returncode == 0

        if system == "darwin":
            osa_bin = shutil.which("osascript")
            if not osa_bin:
                return False
            esc_title = clean_title.replace("\\", "\\\\").replace('"', '\\"')
            esc_body = clean_body.replace("\\", "\\\\").replace('"', '\\"')
            res = subprocess.run(
                [osa_bin, "-e", f'display notification "{esc_body}" with title "{esc_title}"'],
                capture_output=True,
                text=True,
                shell=False,
                timeout=timeout_seconds,
            )
            return res.returncode == 0
    except Exception as exc:
        log_event(logger, logging.DEBUG, "Desktop notification skipped", error=str(exc))
    return False


def format_job_notification(job: DispatchJobRecord) -> tuple[str, str]:
    """Build concise title and body for a finished dispatch job notification."""
    model_part = f" ({job.model})" if job.model else ""
    if job.status == "completed":
        if job.job_type == "workspace_edit":
            if job.worktree_status == "ready_for_review":
                n_files = len(job.changed_files)
                verify_tag = f", verify={job.verify_status}" if job.verify_status else ""
                review_tag = f", peer review queued ({job.review_by})" if job.peer_review_job_id else ""
                title = f"Sift: {job.target_agent}{model_part} edit ready"
                body = f"{job.id}: {n_files} file(s) changed on {job.worktree_branch}{verify_tag}{review_tag} — run: sift worker diff {job.id}"
            else:
                title = f"Sift: {job.target_agent}{model_part} edit finished (no changes)"
                body = f"{job.id} completed with no file changes; result posted to {job.requested_by}'s inbox."
        elif job.reviewed_edit_job_id:
            title = f"Sift: {job.target_agent}{model_part} peer review done"
            body = f"{job.id} reviewed edit {job.reviewed_edit_job_id} — check inbox or run: sift worker diff {job.reviewed_edit_job_id}"
        else:
            title = f"Sift: {job.target_agent}{model_part} review completed"
            body = f"{job.id} ({job.job_type}) finished — result posted to {job.requested_by}'s inbox."
    elif job.status == "failed":
        title = f"Sift: {job.target_agent}{model_part} job failed"
        body = f"{job.id}: {(job.error_message or job.error_code or 'unknown error')[:180]}"
    else:
        title = f"Sift: {job.target_agent}{model_part} job {job.status}"
        body = f"{job.id} ended with status={job.status}."
    return title, body


def notify_dispatch_job_finished(job: DispatchJobRecord, enabled: bool = True) -> bool:
    if not enabled:
        return False
    title, body = format_job_notification(job)
    return send_desktop_notification(title, body)


def format_review_reveal_notification(
    review_id: str,
    review_title: str,
    digest: dict[str, object],
) -> tuple[str, str]:
    """Build desktop notification for a revealed blind review with split verdict or high severity."""
    outcome = str(digest.get("outcome") or "revealed")
    highest_sev = str(digest.get("highest_severity") or "info")
    hotspots = digest.get("convergent_hotspots") or []
    hotspot_part = f", {len(hotspots)} shared hotspot(s)" if isinstance(hotspots, list) and hotspots else ""
    if digest.get("is_split"):
        title = f"Sift: Split blind review ({review_id})"
    else:
        title = f"Sift: {highest_sev.upper()} finding in review ({review_id})"
    body = f"{review_title[:90]} — outcome={outcome}, max_severity={highest_sev}{hotspot_part}. Run: sift reviews show {review_id}"
    return title, body


def notify_review_revealed(
    review_id: str,
    review_title: str,
    digest: dict[str, object],
    enabled: bool = True,
) -> bool:
    if not enabled:
        return False
    if not digest.get("is_split") and not digest.get("has_high_severity"):
        return False
    title, body = format_review_reveal_notification(review_id, review_title, digest)
    return send_desktop_notification(title, body)
