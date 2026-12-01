"""
Configuration loader & path-confinement utilities for Project Init (`projects.yaml`).
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "projects.yaml"


@dataclass
class ProjectConfig:
    """Configuration entry for a single registered codebase."""

    name: str
    local_path: str
    default_branch: str = "main"
    cloud_index_allowed: bool = False
    is_practice_repo: bool = False
    allowed_repo: bool = False
    github_repo: str = ""
    test_commands: List[str] = field(default_factory=lambda: ["pytest -q"])
    protected_paths: List[str] = field(default_factory=list)
    max_files_changed: int = 4
    max_lines_changed: int = 120
    auto_merge_on_approval: bool = False
    frontend_dir: str = ""
    frontend_start_cmd: str = ""
    verify_urls: List[str] = field(default_factory=lambda: ["/"])
    e2e_commands: List[str] = field(default_factory=list)
    backend_health_path: str = "/health"
    include: List[str] = field(default_factory=list)
    exclude: List[str] = field(default_factory=list)
    channels: Dict[str, List[str]] = field(default_factory=dict)

    @property
    def is_allowed_repo(self) -> bool:
        """True when this repository is explicitly enabled for the Coding Agent."""
        return bool(self.allowed_repo or self.is_practice_repo)

    @property
    def root_path(self) -> Path:
        raw = Path(self.local_path)
        if not raw.is_absolute():
            raw = (REPO_ROOT / raw).resolve()
        else:
            raw = raw.resolve()
        return raw


def get_config_path(config_path: Optional[str] = None) -> Path:
    """Resolve active projects.yaml path from explicit arg, env var, or repo default."""
    candidate = config_path or os.environ.get("PROJECTS_CONFIG_PATH")
    if candidate:
        return Path(candidate).expanduser().resolve()
    return DEFAULT_CONFIG_PATH


def load_projects_config(config_path: Optional[str] = None) -> List[ProjectConfig]:
    """Load and validate all project entries from projects.yaml."""
    cfg_file = get_config_path(config_path)
    if not cfg_file.exists():
        return []

    with open(cfg_file, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    raw_projects = data.get("projects") or []
    configs: List[ProjectConfig] = []
    base_dir = cfg_file.parent.resolve()

    for entry in raw_projects:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "")).strip()
        local_path_raw = str(entry.get("local_path", ".")).strip()
        if not name or not local_path_raw:
            continue
        # Resolve relative paths against config file directory
        p = Path(local_path_raw)
        resolved = str((base_dir / p).resolve()) if not p.is_absolute() else str(p.resolve())
        raw_channels = entry.get("channels") or {}
        channels_map: Dict[str, List[str]] = {}
        if isinstance(raw_channels, dict):
            for ch_name, ch_targets in raw_channels.items():
                key = str(ch_name).strip().lower()
                if isinstance(ch_targets, list):
                    channels_map[key] = [str(v).strip() for v in ch_targets if str(v).strip()]
                elif ch_targets is not None and str(ch_targets).strip():
                    channels_map[key] = [str(ch_targets).strip()]

        raw_tests = entry.get("test_commands")
        if isinstance(raw_tests, list) and raw_tests:
            test_cmds = [str(c).strip() for c in raw_tests if str(c).strip()]
        else:
            test_cmds = ["pytest -q"]

        is_allowed_flag = bool(entry.get("allowed_repo", entry.get("is_practice_repo", False)))

        configs.append(
            ProjectConfig(
                name=name,
                local_path=resolved,
                default_branch=str(entry.get("default_branch", "main")).strip() or "main",
                cloud_index_allowed=bool(entry.get("cloud_index_allowed", False)),
                is_practice_repo=is_allowed_flag,
                allowed_repo=is_allowed_flag,
                github_repo=str(entry.get("github_repo", "")).strip(),
                test_commands=test_cmds,
                protected_paths=[str(g).strip() for g in (entry.get("protected_paths") or []) if str(g).strip()],
                max_files_changed=max(1, int(entry.get("max_files_changed", 4) or 4)),
                max_lines_changed=max(10, int(entry.get("max_lines_changed", 120) or 120)),
                auto_merge_on_approval=bool(entry.get("auto_merge_on_approval", False)),
                frontend_dir=str(entry.get("frontend_dir", "")).strip(),
                frontend_start_cmd=str(entry.get("frontend_start_cmd", "")).strip(),
                verify_urls=[str(u).strip() for u in (entry.get("verify_urls") or ["/"]) if str(u).strip()],
                e2e_commands=[str(c).strip() for c in (entry.get("e2e_commands") or []) if str(c).strip()],
                backend_health_path=str(entry.get("backend_health_path", "/health")).strip() or "/health",
                include=[str(g) for g in (entry.get("include") or [])],
                exclude=[str(g) for g in (entry.get("exclude") or [])],
                channels=channels_map,
            )
        )
    return configs


def resolve_target_project(
    channel: str = "",
    channel_ref: Optional[str] = None,
    text: str = "",
    explicit_project: Optional[str] = None,
    config_path: Optional[str] = None,
) -> str:
    """
    Resolve which registered project in projects.yaml owns an incoming message.
    Priority: explicit project -> channel-to-project mapping -> keyword/tag match -> first registered project.
    """
    configs = load_projects_config(config_path=config_path)
    if not configs:
        return (explicit_project or "fixdesk").strip() or "fixdesk"

    by_name = {cfg.name.lower(): cfg.name for cfg in configs}
    if explicit_project and explicit_project.strip().lower() in by_name:
        return by_name[explicit_project.strip().lower()]

    ch_key = (channel or "").strip().lower()
    ref_val = (channel_ref or "").strip().lower()
    if ch_key and ref_val:
        for cfg in configs:
            targets = [t.lower() for t in (cfg.channels.get(ch_key) or [])]
            if ref_val in targets or "*" in targets:
                return cfg.name

    lowered = (text or "").lower()
    explicit_tag = re.search(r"\b(?:project|repo)\s*[:=]\s*([a-z0-9_-]+)", lowered)
    if explicit_tag and explicit_tag.group(1) in by_name:
        return by_name[explicit_tag.group(1)]

    bracket_tag = re.search(r"\[([a-z0-9_-]+)\]", lowered)
    if bracket_tag and bracket_tag.group(1) in by_name:
        return by_name[bracket_tag.group(1)]

    for cfg in configs:
        if re.search(rf"\b{re.escape(cfg.name.lower())}\b", lowered):
            return cfg.name

    return configs[0].name


def get_project_config(project_name: str, config_path: Optional[str] = None) -> ProjectConfig:
    """Lookup a single registered project by name, raising KeyError if missing."""
    for cfg in load_projects_config(config_path=config_path):
        if cfg.name == project_name:
            return cfg
    raise KeyError(f"Project '{project_name}' is not registered in projects.yaml")


def resolve_safe_path(project_root: Path | str, target_path: str) -> Path:
    """
    Resolve `target_path` relative to `project_root` and strictly enforce confinement.
    Blocks '..' escapes, absolute paths outside root, and symlinks pointing outside root.
    """
    root = Path(os.path.realpath(str(project_root)))
    candidate = Path(target_path)
    if candidate.is_absolute():
        resolved = Path(os.path.realpath(str(candidate)))
    else:
        resolved = Path(os.path.realpath(str(root / candidate)))

    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PermissionError(
            f"Access denied: path '{target_path}' escapes project root."
        ) from exc

    return resolved
