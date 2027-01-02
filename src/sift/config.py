"""Configuration model, defaults, dynamic loading, and authorization checks."""

from __future__ import annotations

import getpass
import json
import platform
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from sift.errors import ErrorCode, SiftError
from sift.paths import atomic_write_text, set_private_file_permissions

EFFORT_RANK: dict[str, int] = {
    "none": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "xhigh": 4,
    "max": 5,
    "ultra": 6,
    "persistent": 7,
}

ALLOWED_PROVIDERS: tuple[str, ...] = ("antigravity", "claude", "codex")
ALL_JOB_TYPES: tuple[str, ...] = (
    "read_only_review",
    "independent_review",
    "workspace_edit",
    "workspace_verify",
)


def detect_human_admin_id() -> str:
    """Detect current OS user for human_admin identity without hardcoding any username."""
    raw = getpass.getuser() or "admin"
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-").lower()
    return cleaned or "admin"


class ParticipantConfig(BaseModel):
    id: str
    display_name: str
    role: Literal["agent", "human_admin"] = "agent"
    provider: str | None = None
    allow_mcp: bool = True


class DatabaseConfig(BaseModel):
    busy_timeout_ms: int = Field(default=5000, ge=100, le=120000)
    write_retry_attempts: int = Field(default=6, ge=1, le=50)
    write_retry_base_ms: int = Field(default=25, ge=5, le=2000)


class WorkerConfig(BaseModel):
    enabled: bool = False
    allowed_agents: list[str] = Field(default_factory=list)
    allowed_workspaces: list[str] = Field(default_factory=list)
    allowed_workspace_bases: list[str] = Field(default_factory=list)
    allowed_job_types: list[str] = Field(
        default_factory=lambda: ["read_only_review", "independent_review"]
    )
    allowed_models: dict[str, list[str]] = Field(default_factory=dict)
    max_effort: str | None = None
    max_discussion_rounds: int = Field(default=3, ge=1, le=50)
    max_concurrent_jobs: int = Field(default=2, ge=1, le=16)
    job_timeout_seconds: int = Field(default=600, ge=10, le=7200)
    max_invocations_per_project_per_hour: int = Field(default=20, ge=1, le=1000)
    poll_interval_seconds: float = Field(default=1.5, ge=0.1, le=60.0)
    max_diff_patch_bytes: int = Field(default=65536, ge=1024, le=1048576)
    desktop_notifications: bool = True
    workspace_verify_commands: dict[str, str] = Field(default_factory=dict)


def default_machine_label() -> str:
    sys_name = platform.system().lower() or "unknown"
    node = platform.node() or "local"
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", f"{sys_name}-{node}").strip("-")
    return cleaned or "local"


class SyncConfig(BaseModel):
    enabled: bool = False
    remote_url: str | None = None
    branch: str = "main"
    auto_backup_before_pull: bool = True
    auto_push: bool = False
    auto_push_debounce_seconds: float = Field(default=5.0, ge=0.0, le=300.0)
    machine_label: str = Field(default_factory=default_machine_label)


class SiftConfig(BaseModel):
    version: int = 1
    human_admin_id: str = Field(default_factory=detect_human_admin_id)
    participants: list[ParticipantConfig] = Field(default_factory=list)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    worker: WorkerConfig = Field(default_factory=WorkerConfig)
    sync: SyncConfig = Field(default_factory=SyncConfig)
    log_level: str = "INFO"

    def model_post_init(self, __context: object) -> None:
        if not self.participants:
            self.participants = default_participants(self.human_admin_id)
        # Always enforce human_admin cannot use MCP even if config was hand-edited
        for p in self.participants:
            if p.role == "human_admin" or p.id == self.human_admin_id:
                p.role = "human_admin"
                p.allow_mcp = False

    def get_participant(self, participant_id: str) -> ParticipantConfig | None:
        for p in self.participants:
            if p.id == participant_id:
                return p
        return None

    def is_human_admin(self, actor_id: str) -> bool:
        if actor_id == self.human_admin_id:
            return True
        p = self.get_participant(actor_id)
        return p is not None and p.role == "human_admin"

    def assert_mcp_agent_allowed(self, agent_id: str) -> ParticipantConfig:
        """Strictly bind MCP startup identity and block human_admin impersonation."""
        if self.is_human_admin(agent_id):
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                f"Human administrator '{agent_id}' cannot connect via sift-mcp; use the sift CLI.",
                {"agent_id": agent_id, "role": "human_admin"},
            )
        participant = self.get_participant(agent_id)
        if participant is None:
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                f"Unknown participant '{agent_id}'. Register it in config.json before starting sift-mcp.",
                {"agent_id": agent_id},
            )
        if participant.role == "human_admin" or not participant.allow_mcp:
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                f"Participant '{agent_id}' is not permitted to connect via MCP.",
                {"agent_id": agent_id, "role": participant.role},
            )
        return participant

    def peer_agent_ids(self) -> list[str]:
        return [p.id for p in self.participants if p.role == "agent" and p.allow_mcp]


def default_participants(human_admin_id: str | None = None) -> list[ParticipantConfig]:
    admin_id = human_admin_id or detect_human_admin_id()
    return [
        ParticipantConfig(
            id="antigravity",
            display_name="Google Antigravity",
            role="agent",
            provider="antigravity",
            allow_mcp=True,
        ),
        ParticipantConfig(
            id="claude",
            display_name="Anthropic Claude Code",
            role="agent",
            provider="claude",
            allow_mcp=True,
        ),
        ParticipantConfig(
            id="codex",
            display_name="OpenAI Codex CLI",
            role="agent",
            provider="codex",
            allow_mcp=True,
        ),
        ParticipantConfig(
            id="opencode",
            display_name="OpenCode CLI / Desktop",
            role="agent",
            provider=None,
            allow_mcp=True,
        ),
        ParticipantConfig(
            id=admin_id,
            display_name=f"{admin_id} (Human Admin)",
            role="human_admin",
            provider=None,
            allow_mcp=False,
        ),
    ]


def ensure_participant_registered(
    config_path: Path,
    participant: ParticipantConfig,
    apply: bool = True,
) -> dict[str, Any]:
    """Ensure a participant exists in config.json (idempotently upgrading older configs with a backup)."""
    if not config_path.exists():
        if not apply:
            return {
                "config_path": str(config_path),
                "participant_id": participant.id,
                "registered": False,
                "already_registered": False,
                "would_register": True,
                "backup_path": None,
            }
        cfg = load_config(config_path, create_if_missing=True)
        if cfg.get_participant(participant.id) is not None:
            return {
                "config_path": str(config_path),
                "participant_id": participant.id,
                "registered": True,
                "already_registered": False,
                "would_register": False,
                "backup_path": None,
            }
        insert_at = next(
            (idx for idx, p in enumerate(cfg.participants) if p.role == "human_admin" or p.id == cfg.human_admin_id),
            len(cfg.participants),
        )
        cfg.participants.insert(insert_at, participant)
        save_config(cfg, config_path)
        return {
            "config_path": str(config_path),
            "participant_id": participant.id,
            "registered": True,
            "already_registered": False,
            "would_register": False,
            "backup_path": None,
        }

    cfg = load_config(config_path, create_if_missing=False)
    if cfg.get_participant(participant.id) is not None:
        return {
            "config_path": str(config_path),
            "participant_id": participant.id,
            "registered": False,
            "already_registered": True,
            "would_register": False,
            "backup_path": None,
        }

    if not apply:
        return {
            "config_path": str(config_path),
            "participant_id": participant.id,
            "registered": False,
            "already_registered": False,
            "would_register": True,
            "backup_path": None,
        }

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = config_path.with_name(f"{config_path.name}.sift-backup.{stamp}")
    shutil.copy2(config_path, backup)
    set_private_file_permissions(backup)

    insert_at = next(
        (idx for idx, p in enumerate(cfg.participants) if p.role == "human_admin" or p.id == cfg.human_admin_id),
        len(cfg.participants),
    )
    cfg.participants.insert(insert_at, participant)
    save_config(cfg, config_path)
    return {
        "config_path": str(config_path),
        "participant_id": participant.id,
        "registered": True,
        "already_registered": False,
        "would_register": False,
        "backup_path": str(backup),
    }


def load_config(config_path: Path, create_if_missing: bool = True) -> SiftConfig:
    """Load config.json dynamically from disk, creating defaults if absent."""
    if not config_path.exists():
        cfg = SiftConfig()
        if create_if_missing:
            save_config(cfg, config_path)
        return cfg

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SiftError(
            ErrorCode.VALIDATION_ERROR,
            f"Failed to parse config file {config_path}: {exc}",
            {"config_path": str(config_path)},
        ) from exc

    # Preserve tampered human_admin detection: check raw before post-init normalization
    cfg = SiftConfig.model_validate(raw)
    return cfg


def save_config(cfg: SiftConfig, config_path: Path) -> None:
    """Atomically write config.json with private permissions."""
    # Ensure human_admin never has allow_mcp=True persisted
    for p in cfg.participants:
        if p.role == "human_admin" or p.id == cfg.human_admin_id:
            p.role = "human_admin"
            p.allow_mcp = False
    payload = json.dumps(cfg.model_dump(mode="json"), indent=2, sort_keys=False) + "\n"
    atomic_write_text(config_path, payload)
