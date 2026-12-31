"""Local model discovery, capability profiling, and validation across Antigravity, Claude, and Codex."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sift.config import ALLOWED_PROVIDERS, EFFORT_RANK, WorkerConfig
from sift.db import Database
from sift.errors import ErrorCode, SiftError
from sift.models import ModelProfileRecord, utc_now_iso
from sift.paths import atomic_write_text

EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+?)-(?P<effort>none|low|medium|high|xhigh|max)$")
DISPLAY_EFFORT_PAREN_RE = re.compile(r"\s*\((None|Low|Medium|High|XHigh|Max)\)\s*$", re.IGNORECASE)
SAFE_MODEL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,127}$")
SAFE_EFFORT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class DiscoveredModel:
    provider: str
    model_id: str
    display_name: str
    section: str = "main"
    description: str = ""
    aliases: list[str] | None = None
    supported_efforts: list[str] | None = None
    default_effort: str | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    is_user_default: bool = False
    raw_metadata: dict[str, Any] | None = None


def parse_agy_models_output(output: str) -> list[dict[str, str]]:
    """Parse `agy models` stdout (both tab-separated piped output and multi-space TTY output)."""
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if lower.startswith("fetching ") or lower.startswith("model") and "name" in lower:
            continue
        if set(line) <= {"-", "=", " ", "\t"}:
            continue

        if "\t" in line:
            parts = [p.strip() for p in line.split("\t") if p.strip()]
        else:
            parts = [p.strip() for p in re.split(r"\s{2,}", line) if p.strip()]

        if not parts:
            continue
        slug = parts[0]
        if not SAFE_MODEL_RE.match(slug):
            continue
        if slug in seen:
            continue
        seen.add(slug)
        display_name = parts[1] if len(parts) > 1 else slug
        entries.append({"slug": slug, "display_name": display_name})
    return entries


def group_antigravity_models(entries: list[dict[str, str]]) -> list[DiscoveredModel]:
    """Group effort-suffixed Antigravity slugs into base model families with aliases."""
    groups: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for entry in entries:
        slug = entry["slug"]
        display = entry.get("display_name") or slug
        match = EFFORT_SUFFIX_RE.match(slug)
        if match:
            base_id = match.group("base")
            effort = match.group("effort").lower()
            clean_display = DISPLAY_EFFORT_PAREN_RE.sub("", display).strip() or base_id
        else:
            base_id = slug
            effort = None
            clean_display = display

        if base_id not in groups:
            order.append(base_id)
            section = "main" if base_id.startswith("gemini-") else "overflow"
            groups[base_id] = {
                "model_id": base_id,
                "display_name": clean_display,
                "section": section,
                "aliases": [],
                "efforts": [],
                "raw_entries": [],
            }
        g = groups[base_id]
        g["raw_entries"].append(entry)
        if effort:
            if effort not in g["efforts"]:
                g["efforts"].append(effort)
            if slug != base_id and slug not in g["aliases"]:
                g["aliases"].append(slug)

    results: list[DiscoveredModel] = []
    for base_id in order:
        g = groups[base_id]
        efforts = sorted(g["efforts"], key=lambda e: EFFORT_RANK.get(e, 99))
        default_effort = (
            "medium"
            if "medium" in efforts
            else ("high" if "high" in efforts else (efforts[0] if efforts else None))
        )
        results.append(
            DiscoveredModel(
                provider="antigravity",
                model_id=base_id,
                display_name=g["display_name"],
                section=g["section"],
                description=f"Antigravity model family ({g['display_name']})",
                aliases=g["aliases"],
                supported_efforts=efforts,
                default_effort=default_effort,
                raw_metadata={"entries": g["raw_entries"]},
            )
        )
    return results


class ModelCatalogService:
    """Discovers local models from Claude, Codex, and Antigravity and manages capability profiles."""

    def __init__(
        self,
        db: Database,
        antigravity_cache_path: Path,
        home_dir: Path | None = None,
        agy_command: str | None = None,
    ) -> None:
        self.db = db
        self.antigravity_cache_path = antigravity_cache_path
        self.home_dir = (home_dir or Path.home()).expanduser().resolve()
        self.agy_command = agy_command

    # ---- Discovery from local caches (never reads credentials/tokens) ----

    def discover_claude_models(self) -> list[DiscoveredModel]:
        catalog_dir = self.home_dir / ".claude" / "cache" / "model-catalog"
        settings_path = self.home_dir / ".claude" / "settings.json"

        user_default: str | None = None
        if settings_path.exists():
            try:
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
                if isinstance(settings.get("model"), str):
                    user_default = settings["model"]
            except Exception:
                pass

        if not catalog_dir.exists():
            return []

        candidates = [
            p
            for p in catalog_dir.glob("*.json")
            if p.is_file() and "badge" not in p.name.lower()
        ]
        if not candidates:
            return []

        # Prefer *-cc.json or *-ccd.json, newest by mtime
        preferred = [
            p for p in candidates if p.name.endswith("-cc.json") or p.name.endswith("-ccd.json")
        ]
        pool = preferred or candidates
        newest = max(pool, key=lambda p: p.stat().st_mtime)

        try:
            payload = json.loads(newest.read_text(encoding="utf-8"))
        except Exception:
            return []

        config_node = payload.get("catalog", {}).get("config", {})
        state_node = payload.get("catalog", {}).get("state", {})
        if not user_default and isinstance(state_node.get("model"), str):
            user_default = state_node["model"]

        # Map alias -> target model_id
        alias_map: dict[str, list[str]] = {}
        alias_targets = config_node.get("provider_alias_targets") or {}
        if isinstance(alias_targets, dict):
            for alias, target_obj in alias_targets.items():
                target_id = (
                    target_obj.get("default")
                    if isinstance(target_obj, dict)
                    else (target_obj if isinstance(target_obj, str) else None)
                )
                if target_id:
                    alias_map.setdefault(target_id, []).append(alias)

        raw_models = config_node.get("models") or []
        results: list[DiscoveredModel] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            model_id = item.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue
            if item.get("disabled") is True or item.get("section") == "deprecated":
                continue

            runtime = item.get("runtime") or {}
            thinking = item.get("thinking") or {}
            efforts = list(runtime.get("effort_levels") or [])
            if not efforts and isinstance(thinking.get("effort_options"), list):
                efforts = [
                    opt["id"]
                    for opt in thinking["effort_options"]
                    if isinstance(opt, dict) and isinstance(opt.get("id"), str)
                ]

            aliases = list(alias_map.get(model_id, []))
            section = str(item.get("section") or "main")
            is_def = bool(
                user_default and (user_default == model_id or user_default in aliases)
            )
            results.append(
                DiscoveredModel(
                    provider="claude",
                    model_id=model_id,
                    display_name=str(item.get("name") or model_id),
                    section=section,
                    description=str(item.get("description") or thinking.get("description") or ""),
                    aliases=aliases,
                    supported_efforts=efforts,
                    default_effort=runtime.get("default_effort"),
                    context_window=runtime.get("max_input_tokens"),
                    max_output_tokens=runtime.get("max_output_tokens"),
                    is_user_default=is_def,
                    raw_metadata={
                        "source_file": newest.name,
                        "family": runtime.get("family"),
                        "short_name": item.get("short_name"),
                    },
                )
            )
        return results

    def discover_codex_models(self) -> list[DiscoveredModel]:
        cache_path = self.home_dir / ".codex" / "models_cache.json"
        config_path = self.home_dir / ".codex" / "config.toml"

        user_default: str | None = None
        if config_path.exists():
            try:
                cfg_data = tomllib.loads(config_path.read_text(encoding="utf-8"))
                if isinstance(cfg_data.get("model"), str):
                    user_default = cfg_data["model"]
            except Exception:
                pass

        if not cache_path.exists():
            return []
        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            return []

        raw_models = payload.get("models") or []
        results: list[DiscoveredModel] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            slug = item.get("slug") or item.get("id")
            if not isinstance(slug, str) or not slug:
                continue

            vis = str(item.get("visibility") or "list").lower()
            section = "hidden" if vis == "hide" or vis == "hidden" else "main"

            efforts: list[str] = []
            for lvl in item.get("supported_reasoning_levels") or []:
                if isinstance(lvl, dict) and isinstance(lvl.get("effort"), str):
                    efforts.append(lvl["effort"])
                elif isinstance(lvl, str):
                    efforts.append(lvl)

            results.append(
                DiscoveredModel(
                    provider="codex",
                    model_id=slug,
                    display_name=str(item.get("display_name") or slug),
                    section=section,
                    description=str(item.get("description") or ""),
                    aliases=[],
                    supported_efforts=efforts,
                    default_effort=item.get("default_reasoning_level"),
                    context_window=item.get("context_window"),
                    max_output_tokens=item.get("max_output_tokens"),
                    is_user_default=(user_default == slug),
                    raw_metadata={
                        "visibility": vis,
                        "priority": item.get("priority"),
                        "supported_in_api": item.get("supported_in_api"),
                    },
                )
            )
        return results

    def discover_antigravity_models_from_cache(self) -> list[DiscoveredModel]:
        if not self.antigravity_cache_path.exists():
            return []
        try:
            payload = json.loads(self.antigravity_cache_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        entries = payload.get("entries") or []
        if not isinstance(entries, list):
            return []
        return group_antigravity_models(entries)

    def refresh_antigravity_cache(self, timeout_seconds: int = 45) -> dict[str, Any]:
        """Run `agy models` on demand and write local 0600 cache."""
        agy_bin = self.agy_command or shutil.which("agy")
        if not agy_bin:
            return {
                "ok": False,
                "error": "agy executable not found on PATH",
                "count": 0,
            }
        try:
            proc = subprocess.run(
                [agy_bin, "models"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": f"agy models timed out after {timeout_seconds}s",
                "count": 0,
            }
        except OSError as exc:
            return {"ok": False, "error": str(exc), "count": 0}

        if proc.returncode != 0:
            return {
                "ok": False,
                "error": (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip(),
                "count": 0,
            }

        entries = parse_agy_models_output(proc.stdout)
        cache_doc = {
            "version": 1,
            "synced_at": utc_now_iso(),
            "entries": entries,
        }
        atomic_write_text(
            self.antigravity_cache_path,
            json.dumps(cache_doc, indent=2) + "\n",
        )
        grouped = group_antigravity_models(entries)
        return {
            "ok": True,
            "raw_count": len(entries),
            "grouped_count": len(grouped),
            "cache_path": str(self.antigravity_cache_path),
        }

    # ---- Syncing to SQLite while strictly preserving researched profile fields ----

    def sync_local_catalogs(
        self,
        refresh_antigravity: bool = False,
        providers: list[str] | None = None,
    ) -> dict[str, Any]:
        target_providers = [p for p in (providers or list(ALLOWED_PROVIDERS)) if p in ALLOWED_PROVIDERS]
        summary: dict[str, Any] = {"providers": {}, "antigravity_refresh": None}

        if refresh_antigravity and "antigravity" in target_providers:
            summary["antigravity_refresh"] = self.refresh_antigravity_cache()

        discovered_by_provider: dict[str, list[DiscoveredModel]] = {}
        for provider in target_providers:
            if provider == "claude":
                discovered_by_provider[provider] = self.discover_claude_models()
            elif provider == "codex":
                discovered_by_provider[provider] = self.discover_codex_models()
            elif provider == "antigravity":
                discovered_by_provider[provider] = self.discover_antigravity_models_from_cache()

        now = utc_now_iso()

        def _tx(conn) -> None:
            for provider, models in discovered_by_provider.items():
                seen_ids: set[str] = set()
                for m in models:
                    seen_ids.add(m.model_id)
                    conn.execute(
                        """
                        INSERT INTO model_profiles (
                            provider, model_id, display_name, section, description,
                            aliases_json, supported_efforts_json, default_effort,
                            context_window, max_output_tokens, is_user_default,
                            is_available, raw_metadata_json, last_synced_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(provider, model_id) DO UPDATE SET
                            display_name = excluded.display_name,
                            section = excluded.section,
                            description = excluded.description,
                            aliases_json = excluded.aliases_json,
                            supported_efforts_json = excluded.supported_efforts_json,
                            default_effort = excluded.default_effort,
                            context_window = excluded.context_window,
                            max_output_tokens = excluded.max_output_tokens,
                            is_user_default = excluded.is_user_default,
                            is_available = 1,
                            raw_metadata_json = excluded.raw_metadata_json,
                            last_synced_at = excluded.last_synced_at
                        """,
                        (
                            provider,
                            m.model_id,
                            m.display_name,
                            m.section,
                            m.description,
                            json.dumps(m.aliases or []),
                            json.dumps(m.supported_efforts or []),
                            m.default_effort,
                            m.context_window,
                            m.max_output_tokens,
                            1 if m.is_user_default else 0,
                            json.dumps(m.raw_metadata or {}),
                            now,
                        ),
                    )

                # Mark previously known models not present in this sync as unavailable
                # (only if we discovered at least 1 model from the source so missing cache doesn't wipe)
                if seen_ids:
                    placeholders = ",".join("?" for _ in seen_ids)
                    conn.execute(
                        f"""
                        UPDATE model_profiles
                        SET is_available = 0, last_synced_at = ?
                        WHERE provider = ? AND model_id NOT IN ({placeholders})
                        """,
                        (now, provider, *seen_ids),
                    )
                summary["providers"][provider] = len(seen_ids)

        self.db.run_write(_tx)
        return summary

    def list_models(
        self,
        provider: str | None = None,
        include_unavailable: bool = False,
        sync_passive: bool = True,
    ) -> list[ModelProfileRecord]:
        """List stored models, optionally passively syncing local file caches (zero network calls)."""
        if sync_passive:
            self.sync_local_catalogs(
                refresh_antigravity=False,
                providers=[provider] if provider else None,
            )

        clauses: list[str] = []
        params: list[Any] = []
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        if not include_unavailable:
            clauses.append("is_available = 1")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM model_profiles
                {where}
                ORDER BY provider ASC,
                         CASE section WHEN 'main' THEN 0 WHEN 'overflow' THEN 1 ELSE 2 END,
                         model_id ASC
                """,
                params,
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def upsert_profile(
        self,
        provider: str,
        model_id: str,
        profile_summary: str,
        strengths: list[str] | None = None,
        weaknesses: list[str] | None = None,
        recommended_tasks: list[str] | None = None,
        speed_tier: str | None = None,
        cost_tier: str | None = None,
        effort_by_task: dict[str, str] | None = None,
        source_urls: list[str] | None = None,
        profiled_by: str = "agent",
    ) -> ModelProfileRecord:
        if provider not in ALLOWED_PROVIDERS:
            raise SiftError(
                ErrorCode.MODEL_VALIDATION_ERROR,
                f"Unknown provider '{provider}'. Expected one of {ALLOWED_PROVIDERS}.",
                {"provider": provider},
            )
        if not model_id or not SAFE_MODEL_RE.match(model_id):
            raise SiftError(
                ErrorCode.MODEL_VALIDATION_ERROR,
                f"Invalid model_id '{model_id}'.",
                {"model_id": model_id},
            )

        now = utc_now_iso()

        def _tx(conn) -> ModelProfileRecord:
            existing = conn.execute(
                "SELECT * FROM model_profiles WHERE provider = ? AND model_id = ?",
                (provider, model_id),
            ).fetchone()
            if existing is None:
                # Allow storing a profile even before a catalog sync (or for a custom alias)
                conn.execute(
                    """
                    INSERT INTO model_profiles (
                        provider, model_id, display_name, section, description,
                        is_available, profile_summary, strengths_json, weaknesses_json,
                        recommended_tasks_json, speed_tier, cost_tier, effort_by_task_json,
                        source_urls_json, profiled_at, profiled_by
                    ) VALUES (?, ?, ?, 'main', '', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        provider,
                        model_id,
                        model_id,
                        profile_summary,
                        json.dumps(strengths or []),
                        json.dumps(weaknesses or []),
                        json.dumps(recommended_tasks or []),
                        speed_tier,
                        cost_tier,
                        json.dumps(effort_by_task or {}),
                        json.dumps(source_urls or []),
                        now,
                        profiled_by,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE model_profiles SET
                        profile_summary = ?,
                        strengths_json = ?,
                        weaknesses_json = ?,
                        recommended_tasks_json = ?,
                        speed_tier = ?,
                        cost_tier = ?,
                        effort_by_task_json = ?,
                        source_urls_json = ?,
                        profiled_at = ?,
                        profiled_by = ?
                    WHERE provider = ? AND model_id = ?
                    """,
                    (
                        profile_summary,
                        json.dumps(strengths or []),
                        json.dumps(weaknesses or []),
                        json.dumps(recommended_tasks or []),
                        speed_tier,
                        cost_tier,
                        json.dumps(effort_by_task or {}),
                        json.dumps(source_urls or []),
                        now,
                        profiled_by,
                        provider,
                        model_id,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM model_profiles WHERE provider = ? AND model_id = ?",
                (provider, model_id),
            ).fetchone()
            return self._row_to_record(row)

        return self.db.run_write(_tx)

    def validate_and_resolve_selection(
        self,
        provider: str,
        model: str | None,
        effort: str | None,
        worker_cfg: WorkerConfig,
    ) -> tuple[str | None, str | None]:
        """Validate (model, effort) against local catalog + worker allowlists, resolving aliases."""
        if provider not in ALLOWED_PROVIDERS:
            raise SiftError(
                ErrorCode.MODEL_VALIDATION_ERROR,
                f"Unsupported provider '{provider}'.",
                {"provider": provider},
            )

        if model is not None:
            model = model.strip()
            if not model or model.startswith("-") or not SAFE_MODEL_RE.match(model):
                raise SiftError(
                    ErrorCode.MODEL_VALIDATION_ERROR,
                    f"Invalid or unsafe model identifier '{model}'.",
                    {"provider": provider, "model": model},
                )

        if effort is not None:
            effort = effort.strip().lower()
            if not effort or effort.startswith("-") or not SAFE_EFFORT_RE.match(effort):
                raise SiftError(
                    ErrorCode.MODEL_VALIDATION_ERROR,
                    f"Invalid or unsafe effort level '{effort}'.",
                    {"provider": provider, "effort": effort},
                )

        models = self.list_models(provider=provider, include_unavailable=False, sync_passive=True)
        resolved_model = model
        resolved_effort = effort
        matched_record: ModelProfileRecord | None = None

        if model is not None:
            if models:
                # Match exact model_id or alias
                for rec in models:
                    if rec.model_id == model:
                        matched_record = rec
                        resolved_model = rec.model_id
                        break
                    if model in rec.aliases:
                        matched_record = rec
                        resolved_model = rec.model_id
                        # Infer effort from effort-suffixed alias (e.g. gemini-4-hydrogen-low)
                        if resolved_effort is None:
                            m = EFFORT_SUFFIX_RE.match(model)
                            if m:
                                resolved_effort = m.group("effort").lower()
                        break

                if matched_record is None:
                    raise SiftError(
                        ErrorCode.MODEL_VALIDATION_ERROR,
                        f"Model '{model}' is not installed/available for provider '{provider}'.",
                        {
                            "provider": provider,
                            "model": model,
                            "available_models": [r.model_id for r in models],
                        },
                    )
            else:
                # No catalog available yet; still infer effort if antigravity effort-suffixed
                if provider == "antigravity" and resolved_effort is None:
                    m = EFFORT_SUFFIX_RE.match(model)
                    if m:
                        resolved_model = m.group("base")
                        resolved_effort = m.group("effort").lower()

        # Check supported efforts on matched catalog model
        if resolved_effort is not None and matched_record is not None:
            if matched_record.supported_efforts and resolved_effort not in matched_record.supported_efforts:
                raise SiftError(
                    ErrorCode.MODEL_VALIDATION_ERROR,
                    (
                        f"Effort '{resolved_effort}' is not supported by {provider}:{matched_record.model_id}. "
                        f"Supported: {matched_record.supported_efforts}."
                    ),
                    {
                        "provider": provider,
                        "model": matched_record.model_id,
                        "effort": resolved_effort,
                        "supported_efforts": matched_record.supported_efforts,
                    },
                )

        # Enforce worker.allowed_models if configured for this provider
        allowed_for_provider = worker_cfg.allowed_models.get(provider)
        if allowed_for_provider:
            check_target = resolved_model or model
            if check_target is None:
                raise SiftError(
                    ErrorCode.MODEL_VALIDATION_ERROR,
                    f"Provider '{provider}' requires an explicit model from allowed_models: {allowed_for_provider}.",
                    {"provider": provider, "allowed_models": allowed_for_provider},
                )
            allowed_set = set(allowed_for_provider)
            aliases_set = set(matched_record.aliases) if matched_record else set()
            if check_target not in allowed_set and model not in allowed_set and not (aliases_set & allowed_set):
                raise SiftError(
                    ErrorCode.MODEL_VALIDATION_ERROR,
                    f"Model '{check_target}' is not in worker.allowed_models for '{provider}'.",
                    {
                        "provider": provider,
                        "model": check_target,
                        "allowed_models": allowed_for_provider,
                    },
                )

        # Enforce worker.max_effort cap
        if worker_cfg.max_effort and resolved_effort is not None:
            cap = worker_cfg.max_effort.lower()
            cap_rank = EFFORT_RANK.get(cap)
            eff_rank = EFFORT_RANK.get(resolved_effort)
            if cap_rank is not None and eff_rank is not None and eff_rank > cap_rank:
                raise SiftError(
                    ErrorCode.MODEL_VALIDATION_ERROR,
                    f"Requested effort '{resolved_effort}' exceeds worker.max_effort '{cap}'.",
                    {"effort": resolved_effort, "max_effort": cap},
                )

        return resolved_model, resolved_effort

    def unprofiled_main_models(self, sync_passive: bool = True) -> list[dict[str, str]]:
        models = self.list_models(include_unavailable=False, sync_passive=sync_passive)
        return [
            {"provider": m.provider, "model_id": m.model_id, "display_name": m.display_name}
            for m in models
            if m.section == "main" and not m.profile_summary
        ]

    @staticmethod
    def _row_to_record(row: Any) -> ModelProfileRecord:
        return ModelProfileRecord(
            provider=row["provider"],
            model_id=row["model_id"],
            display_name=row["display_name"],
            section=row["section"],
            description=row["description"],
            aliases=json.loads(row["aliases_json"] or "[]"),
            supported_efforts=json.loads(row["supported_efforts_json"] or "[]"),
            default_effort=row["default_effort"],
            context_window=row["context_window"],
            max_output_tokens=row["max_output_tokens"],
            is_user_default=bool(row["is_user_default"]),
            is_available=bool(row["is_available"]),
            raw_metadata=json.loads(row["raw_metadata_json"] or "{}"),
            profile_summary=row["profile_summary"],
            strengths=json.loads(row["strengths_json"] or "[]"),
            weaknesses=json.loads(row["weaknesses_json"] or "[]"),
            recommended_tasks=json.loads(row["recommended_tasks_json"] or "[]"),
            speed_tier=row["speed_tier"],
            cost_tier=row["cost_tier"],
            effort_by_task=json.loads(row["effort_by_task_json"] or "{}"),
            source_urls=json.loads(row["source_urls_json"] or "[]"),
            profiled_at=row["profiled_at"],
            profiled_by=row["profiled_by"],
            last_synced_at=row["last_synced_at"],
        )
