"""
Configuration loader, multi-repo routing, per-repo permission checks & path confinement (`projects.yaml`).
Supports multiple repositories cleanly while storing ONLY environment variable references (never tokens)
and strictly forbidding any production deployment target.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "projects.yaml"

ALLOWED_DEPLOY_ENVIRONMENTS = ("staging", "none")
FORBIDDEN_DEPLOY_ENV_NAMES = {"prod", "production", "live", "master", "release"}

_RAW_TOKEN_PATTERNS = (
    re.compile(r"^github_pat_[A-Za-z0-9_]{10,}$"),
    re.compile(r"^gh[pousr]_[A-Za-z0-9]{10,}$"),
    re.compile(r"^xox[baprs]-[A-Za-z0-9-]{10,}$"),
    re.compile(r"^AIza[0-9A-Za-z_-]{12,}$"),
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
)


def validate_token_env_reference(env_var_name: str) -> str:
    """Ensure token references are environment variable names, NEVER raw secret values."""
    clean = str(env_var_name or "GITHUB_TOKEN").strip() or "GITHUB_TOKEN"
    for pat in _RAW_TOKEN_PATTERNS:
        if pat.search(clean):
            raise ValueError(
                "Invalid github_token_env: must be an environment variable name (e.g. 'GITHUB_TOKEN'), never a raw token."
            )
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", clean):
        raise ValueError(
            f"Invalid github_token_env '{clean}': must be a valid environment variable identifier."
        )
    return clean


def validate_allowed_deploy_env(env_name: str) -> str:
    """Ensure deploy target is strictly 'staging' or 'none' (production path forbidden)."""
    clean = str(env_name or "none").strip().lower() or "none"
    if clean in FORBIDDEN_DEPLOY_ENV_NAMES or "prod" in clean:
        raise ValueError(
            f"Refused: deployment environment '{env_name}' is forbidden. "
            "FixDesk strictly permits 'staging' or 'none' (no production deploy path exists)."
        )
    if clean not in ALLOWED_DEPLOY_ENVIRONMENTS:
        raise ValueError(
            f"Unsupported deploy environment '{env_name}'. Allowed values: {ALLOWED_DEPLOY_ENVIRONMENTS}."
        )
    return clean


@dataclass
class ProjectResolution:
    """Structured multi-repo resolution outcome including ambiguity diagnostics."""

    project_name: str
    ambiguous: bool = False
    candidates: List[str] = field(default_factory=list)
    matched_by: str = "default"
    prompt_message: Optional[str] = None


@dataclass
class ProjectConfig:
    """Configuration entry for a single registered repository."""

    name: str
    local_path: str
    clone_url: str = ""
    default_branch: str = "main"
    cloud_index_allowed: bool = False
    is_practice_repo: bool = False
    allowed_repo: bool = False
    github_repo: str = ""
    github_token_env: str = "GITHUB_TOKEN"
    test_commands: List[str] = field(default_factory=lambda: ["pytest -q"])
    protected_paths: List[str] = field(default_factory=list)
    max_files_changed: int = 4
    max_lines_changed: int = 120
    auto_merge_on_approval: bool = False
    allowed_deploy_env: str = "staging"
    deploy_workflow: str = "deploy-staging.yml"
    allowed_channels: List[str] = field(default_factory=lambda: ["*"])
    allowed_senders: List[str] = field(default_factory=lambda: ["*"])
    keywords: List[str] = field(default_factory=list)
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

    def get_scoped_github_token(self) -> str:
        """Read ONLY this repository's referenced env variable (never from config text)."""
        env_key = validate_token_env_reference(self.github_token_env)
        raw = os.environ.get(env_key, "").strip()
        if raw.startswith(("your_", "placeholder_")):
            return ""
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
        local_path_raw = str(entry.get("local_path", "")).strip()
        clone_url_raw = str(entry.get("clone_url", "")).strip()
        if not name or (not local_path_raw and not clone_url_raw):
            continue
        if clone_url_raw:
            for pat in _RAW_TOKEN_PATTERNS:
                if pat.search(clone_url_raw):
                    raise ValueError(
                        f"Project '{name}' clone_url must not contain embedded credentials or tokens."
                    )

        resolved = ""
        if local_path_raw:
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
        token_env = validate_token_env_reference(entry.get("github_token_env", "GITHUB_TOKEN"))
        deploy_env = validate_allowed_deploy_env(entry.get("allowed_deploy_env", "staging"))
        deploy_workflow = str(entry.get("deploy_workflow", "deploy-staging.yml")).strip() or "deploy-staging.yml"

        raw_allowed_channels = entry.get("allowed_channels")
        if isinstance(raw_allowed_channels, list) and raw_allowed_channels:
            allowed_channels = [str(c).strip().lower() for c in raw_allowed_channels if str(c).strip()]
        else:
            allowed_channels = ["*"]

        raw_allowed_senders = entry.get("allowed_senders")
        if isinstance(raw_allowed_senders, list) and raw_allowed_senders:
            allowed_senders = [str(s).strip().lower() for s in raw_allowed_senders if str(s).strip()]
        else:
            allowed_senders = ["*"]

        keywords = [str(k).strip().lower() for k in (entry.get("keywords") or []) if str(k).strip()]

        configs.append(
            ProjectConfig(
                name=name,
                local_path=resolved,
                clone_url=clone_url_raw,
                default_branch=str(entry.get("default_branch", "main")).strip() or "main",
                cloud_index_allowed=bool(entry.get("cloud_index_allowed", False)),
                is_practice_repo=is_allowed_flag,
                allowed_repo=is_allowed_flag,
                github_repo=str(entry.get("github_repo", "")).strip(),
                github_token_env=token_env,
                test_commands=test_cmds,
                protected_paths=[str(g).strip() for g in (entry.get("protected_paths") or []) if str(g).strip()],
                max_files_changed=max(1, int(entry.get("max_files_changed", 4) or 4)),
                max_lines_changed=max(10, int(entry.get("max_lines_changed", 120) or 120)),
                auto_merge_on_approval=bool(entry.get("auto_merge_on_approval", False)),
                allowed_deploy_env=deploy_env,
                deploy_workflow=deploy_workflow,
                allowed_channels=allowed_channels,
                allowed_senders=allowed_senders,
                keywords=keywords,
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


def resolve_target_project_with_ambiguity(
    channel: str = "",
    channel_ref: Optional[str] = None,
    text: str = "",
    explicit_project: Optional[str] = None,
    config_path: Optional[str] = None,
) -> ProjectResolution:
    """
    Resolve which registered repository owns an incoming message cleanly:
    1. Explicit `explicit_project` argument or `project:<name>` / `[name]` tag
    2. Exact channel mapping (`projects[].channels[channel]`) first
    3. Repository name / keywords second (flagging ambiguity if >=2 repos match or multiple repos exist with no match)
    """
    configs = load_projects_config(config_path=config_path)
    if not configs:
        name = (explicit_project or "fixdesk").strip() or "fixdesk"
        return ProjectResolution(project_name=name, ambiguous=False, candidates=[name], matched_by="default")

    by_name = {cfg.name.lower(): cfg.name for cfg in configs}
    if explicit_project and explicit_project.strip().lower() in by_name:
        chosen = by_name[explicit_project.strip().lower()]
        return ProjectResolution(project_name=chosen, ambiguous=False, candidates=[chosen], matched_by="explicit")

    lowered = (text or "").lower()
    explicit_tag = re.search(r"\b(?:project|repo)\s*[:=]\s*([a-z0-9_-]+)", lowered)
    if explicit_tag and explicit_tag.group(1) in by_name:
        chosen = by_name[explicit_tag.group(1)]
        return ProjectResolution(project_name=chosen, ambiguous=False, candidates=[chosen], matched_by="tag")

    bracket_tag = re.search(r"\[([a-z0-9_-]+)\]", lowered)
    if bracket_tag and bracket_tag.group(1) in by_name:
        chosen = by_name[bracket_tag.group(1)]
        return ProjectResolution(project_name=chosen, ambiguous=False, candidates=[chosen], matched_by="tag")

    # 1. Channel mapping first (exact channel_ref hits beat wildcards)
    ch_key = (channel or "").strip().lower()
    ref_val = (channel_ref or "").strip().lower()
    if ch_key and ref_val:
        exact_channel_hits: List[str] = []
        for cfg in configs:
            targets = [t.lower() for t in (cfg.channels.get(ch_key) or [])]
            if ref_val in targets:
                exact_channel_hits.append(cfg.name)
        if len(exact_channel_hits) == 1:
            return ProjectResolution(
                project_name=exact_channel_hits[0],
                ambiguous=False,
                candidates=exact_channel_hits,
                matched_by="channel_mapping",
            )
        if len(exact_channel_hits) > 1:
            cand_list = ", ".join(exact_channel_hits)
            return ProjectResolution(
                project_name=exact_channel_hits[0],
                ambiguous=True,
                candidates=exact_channel_hits,
                matched_by="ambiguous_channel",
                prompt_message=f"Channel mapping matches multiple projects ({cand_list}). Which project do you mean? Reply with [project_name].",
            )

    # 2. Keyword matching second
    kw_hits: List[str] = []
    for cfg in configs:
        matched = False
        if re.search(rf"\b{re.escape(cfg.name.lower())}\b", lowered):
            matched = True
        else:
            for kw in cfg.keywords:
                if re.search(rf"\b{re.escape(kw)}\b", lowered):
                    matched = True
                    break
        if matched and cfg.name not in kw_hits:
            kw_hits.append(cfg.name)

    if len(kw_hits) == 1:
        return ProjectResolution(
            project_name=kw_hits[0],
            ambiguous=False,
            candidates=kw_hits,
            matched_by="keyword",
        )
    if len(kw_hits) > 1:
        cand_list = ", ".join(kw_hits)
        return ProjectResolution(
            project_name=kw_hits[0],
            ambiguous=True,
            candidates=kw_hits,
            matched_by="ambiguous_keywords",
            prompt_message=f"Ambiguous project reference matching: {cand_list}. Which project do you mean? Reply with [project_name].",
        )

    # Wildcard channel mapping fallback when no keyword matched
    if ch_key:
        wildcard_hits = [
            cfg.name
            for cfg in configs
            if "*" in [t.lower() for t in (cfg.channels.get(ch_key) or [])]
        ]
        if len(wildcard_hits) == 1:
            return ProjectResolution(
                project_name=wildcard_hits[0],
                ambiguous=False,
                candidates=wildcard_hits,
                matched_by="channel_wildcard",
            )

    if len(configs) == 1:
        return ProjectResolution(
            project_name=configs[0].name,
            ambiguous=False,
            candidates=[configs[0].name],
            matched_by="single_repo",
        )

    # Multiple repos registered, neither channel nor keywords uniquely identified one
    all_names = [c.name for c in configs]
    cand_list = ", ".join(all_names)
    return ProjectResolution(
        project_name=configs[0].name,
        ambiguous=True,
        candidates=all_names,
        matched_by="ambiguous_default",
        prompt_message=f"Could not map message to a single project ({cand_list}). Which project do you mean? Reply with [project_name].",
    )


def resolve_target_project(
    channel: str = "",
    channel_ref: Optional[str] = None,
    text: str = "",
    explicit_project: Optional[str] = None,
    config_path: Optional[str] = None,
) -> str:
    """Backwards-compatible helper returning the resolved primary project slug."""
    res = resolve_target_project_with_ambiguity(
        channel=channel,
        channel_ref=channel_ref,
        text=text,
        explicit_project=explicit_project,
        config_path=config_path,
    )
    return res.project_name


def check_project_channel_and_sender_permission(
    cfg: ProjectConfig,
    *,
    channel: str,
    sender_id: str = "",
    sender_email: str = "",
    channel_ref: str = "",
) -> Optional[str]:
    """
    Validate per-repo `allowed_channels` and `allowed_senders`.
    Returns a human-readable refusal reason if blocked, else None.
    """
    ch = (channel or "webhook").strip().lower()
    allowed_chs = [c.lower() for c in (cfg.allowed_channels or ["*"])]
    if "*" not in allowed_chs and ch not in allowed_chs:
        return f"Channel '{ch}' is not permitted for repository '{cfg.name}' (allowed: {', '.join(allowed_chs)})."

    # Optional per-channel ref restriction when `cfg.channels[ch]` lists explicit non-wildcard targets
    ch_targets = [t.lower() for t in (cfg.channels.get(ch) or [])]
    if ch_targets and "*" not in ch_targets and channel_ref:
        if channel_ref.strip().lower() not in ch_targets:
            return f"Channel target '{channel_ref}' is not mapped/allowed for repository '{cfg.name}'."

    allowed_senders = [s.lower() for s in (cfg.allowed_senders or ["*"])]
    if "*" not in allowed_senders:
        candidates = {
            v.strip().lower()
            for v in (sender_id, sender_email)
            if v and str(v).strip()
        }
        domain = ""
        if sender_email and "@" in sender_email:
            domain = "@" + sender_email.split("@", 1)[1].strip().lower()
        permitted = bool(
            candidates.intersection(allowed_senders)
            or (domain and domain in allowed_senders)
        )
        if not permitted:
            return f"Sender '{sender_id or sender_email or 'unknown'}' is not on the allowed_senders list for '{cfg.name}'."

    return None


def update_project_config_entry(
    project_name: str,
    updates: Dict[str, Any],
    config_path: Optional[str] = None,
) -> ProjectConfig:
    """Safely update non-secret configuration fields for a project in projects.yaml (Admin only)."""
    cfg_file = get_config_path(config_path)
    if not cfg_file.exists():
        raise KeyError(f"Config file '{cfg_file}' not found.")

    with open(cfg_file, "r", encoding="utf-8") as fh:
        raw_data = yaml.safe_load(fh) or {}

    raw_projects = raw_data.get("projects") or []
    found_idx: Optional[int] = None
    for idx, entry in enumerate(raw_projects):
        if isinstance(entry, dict) and str(entry.get("name", "")).strip() == project_name:
            found_idx = idx
            break
    if found_idx is None:
        raise KeyError(f"Project '{project_name}' is not registered in projects.yaml")

    entry = dict(raw_projects[found_idx])
    if "default_branch" in updates and str(updates["default_branch"]).strip():
        entry["default_branch"] = str(updates["default_branch"]).strip()
    if "allowed_deploy_env" in updates:
        entry["allowed_deploy_env"] = validate_allowed_deploy_env(str(updates["allowed_deploy_env"]))
    if "deploy_workflow" in updates and str(updates["deploy_workflow"]).strip():
        entry["deploy_workflow"] = str(updates["deploy_workflow"]).strip()
    if "github_token_env" in updates:
        entry["github_token_env"] = validate_token_env_reference(str(updates["github_token_env"]))
    if "allowed_channels" in updates and isinstance(updates["allowed_channels"], list):
        entry["allowed_channels"] = [str(c).strip().lower() for c in updates["allowed_channels"] if str(c).strip()] or ["*"]
    if "allowed_senders" in updates and isinstance(updates["allowed_senders"], list):
        entry["allowed_senders"] = [str(s).strip().lower() for s in updates["allowed_senders"] if str(s).strip()] or ["*"]
    if "allowed_repo" in updates:
        flag = bool(updates["allowed_repo"])
        entry["allowed_repo"] = flag
        entry["is_practice_repo"] = flag

    raw_projects[found_idx] = entry
    raw_data["projects"] = raw_projects
    cfg_file.write_text(yaml.safe_dump(raw_data, sort_keys=False), encoding="utf-8")
    return get_project_config(project_name, config_path=str(cfg_file))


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
