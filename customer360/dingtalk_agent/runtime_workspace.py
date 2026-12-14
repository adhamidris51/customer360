from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .intelligence_client import RetrievalAccess


@dataclass(frozen=True)
class RuntimeContext:
    cwd: Path
    sandbox_policy: dict[str, object]
    disposable: bool = True
    protect_run_history: bool = False


class RuntimeWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.shared = self.root / "shared"
        self.guidance = self.shared / "guidance"
        self.skills = self.shared / "skills"
        self.scratch = self.root / "scratch"
        self.employees = self.root / "employees"
        self.groups = self.root / "groups"
        self.automations = self.root / "automations"
        self.workflows = self.root / "workflows"
        self.runtime_guidance = self.shared / "runtime"

    def initialize(self) -> None:
        self.guidance.mkdir(parents=True, exist_ok=True)
        self.skills.mkdir(parents=True, exist_ok=True)
        self.scratch.mkdir(parents=True, exist_ok=True)
        _directory(self.employees)
        _directory(self.groups)
        _directory(self.automations)
        _directory(self.workflows)
        self.runtime_guidance.mkdir(parents=True, exist_ok=True)

    def sync_assets(self, assets: list[dict[str, object]]) -> None:
        """Atomically materialize only service-published shared runtime assets."""
        expected: dict[str, str] = {}
        validated = []
        for asset in assets:
            relative = _asset_path(asset)
            content = str(asset.get("content") or "")
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if content_hash != str(asset.get("content_hash") or ""):
                raise ValueError(f"Runtime asset hash mismatch: {relative}")
            if relative in expected:
                raise ValueError(f"Duplicate runtime asset path: {relative}")
            validated.append((relative, content))
            expected[relative] = content_hash
        self.initialize()
        for relative, content in validated:
            target = self.shared / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_text(target, content)

        manifest_path = self.shared / ".published-assets.json"
        previous: dict[str, str] = {}
        if manifest_path.exists():
            try:
                loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    previous = {str(key): str(value) for key, value in loaded.items()}
            except (OSError, ValueError, json.JSONDecodeError):
                previous = {}
        for relative in previous.keys() - expected.keys():
            target = self.shared / _validated_relative_path(relative)
            if target.is_file() or target.is_symlink():
                target.unlink()
        _atomic_text(
            manifest_path,
            json.dumps(expected, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        )

    def for_access(self, access: RetrievalAccess) -> RuntimeContext:
        self.initialize()
        group = access.role == "group"
        if not access.principal_id.strip():
            raise ValueError("A verified principal is required.")
        # The authorization service assigns a distinct principal to every group.
        # Sandbox permissions, not directory naming, enforce filesystem isolation.
        if group and not access.principal_id.startswith("group:"):
            raise ValueError("A group-specific access identity is required.")
        key = hashlib.sha256(access.principal_id.encode("utf-8")).hexdigest()
        cwd = (
            self.groups / ("group_" + key)
            if group
            else self.employees / ("employee_" + key)
        )
        if access.role == "automation":
            if not access.workspace_id:
                raise ValueError("An automation job identity is required.")
            cwd = resolve_run_directory(self.automations, access.workspace_id)
        if access.role == "automation" and access.workflow_id:
            key = hashlib.sha256((access.principal_id + "\0" + access.workflow_id).encode()).hexdigest()
            shared = self.workflows / key
            _directory(shared)
            cwd = adopt_run_directory(self.automations, access.workspace_id, shared)
        else:
            _directory(cwd)
        self._prepare(cwd, group=group, automation=access.role == "automation")
        roots = [str(cwd)]
        if access.role == "automation" and access.workflow_id:
            fd = os.open(cwd, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                _managed_link(fd, "workflow", shared)
            finally:
                os.close(fd)
            roots.append(str(shared))
        return RuntimeContext(
            cwd=cwd,
            disposable=False,
            protect_run_history=access.role == "automation" and bool(access.workflow_id),
            sandbox_policy={
                "type": "workspaceWrite",
                "writableRoots": roots,
                "networkAccess": False,
            },
        )

    def cleanup(self, context: RuntimeContext) -> None:
        if not context.disposable:
            return
        target = context.cwd.resolve()
        scratch = self.scratch.resolve()
        if target.parent != scratch or not target.name.startswith("turn_"):
            raise ValueError("Refusing to clean an unexpected runtime directory.")
        if target.exists():
            shutil.rmtree(target)

    def _prepare(self, cwd: Path, *, group: bool, automation: bool = False) -> None:
        # Directory descriptors keep setup anchored even if a running turn
        # renames .agents. Never follow an employee-created link in trusted code.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            fd = os.open(cwd, flags)
            try:
                try:
                    os.mkdir(".agents", mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                skill_fd = os.open(".agents", flags, dir_fd=fd)
                try:
                    _managed_link(skill_fd, "skills", self.skills)
                finally:
                    os.close(skill_fd)
            finally:
                os.close(fd)
        except OSError as error:
            raise ValueError("Invalid reserved workspace guidance path.") from error


def resolve_run_directory(files_root: Path, run_id: str) -> Path:
    """Resolve only the trusted, exact legacy alias for a relocated run.

    Never relax generic workspace symlink checks or follow user-created child
    links. Original report paths/IDs stay valid; files are not copied.
    """
    legacy = files_root / hashlib.sha256(run_id.encode()).hexdigest()
    if not legacy.is_symlink():
        return legacy
    target = Path(os.readlink(legacy))
    workflows = files_root.parent / 'workflows'
    if (not target.is_absolute() or target.name != legacy.name or target.parent.name != 'runs'
            or target.parent.parent.parent != workflows
            or not re.fullmatch(r'[a-f0-9]{64}', target.parent.parent.name)):
        raise ValueError('Invalid legacy run workspace alias.')
    from .workspace_files import workspace_directory
    with workspace_directory(workflows, (target.parent.parent.name, 'runs', legacy.name)):
        pass
    return target


def adopt_run_directory(files_root: Path, run_id: str, workflow: Path) -> Path:
    """Same-filesystem rename with a legacy alias; idempotent across restarts."""
    import fcntl
    legacy = files_root / hashlib.sha256(run_id.encode()).hexdigest()
    target = workflow / 'runs' / legacy.name
    from .workspace_files import workspace_directory
    # Serialize trusted setup on the protected parent directory, not a lock file
    # writable by the model. Existing production runs are adopted while idle.
    with workspace_directory(files_root) as parent:
        fcntl.flock(parent, fcntl.LOCK_EX)
        with workspace_directory(workflow, ('runs',), create=True):
            pass
        if legacy.is_symlink():
            if resolve_run_directory(files_root, run_id) != target:
                raise ValueError('Run workspace belongs to a different automation.')
            return target
        if legacy.exists():
            if target.exists() or target.is_symlink():
                raise ValueError('Both legacy and workflow run directories exist.')
            _directory(legacy)
            legacy.rename(target)
        else:
            _directory(target)
        legacy.symlink_to(target, target_is_directory=True)
    return target


def _directory(path: Path) -> None:
    """Never let employee-controlled symlinks redirect trusted setup writes."""
    if path.is_symlink():
        raise ValueError("Runtime directory cannot be a symlink.")
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Invalid runtime directory.")


def _managed_link(directory_fd: int, name: str, target: Path) -> None:
    try:
        os.symlink(target, name, dir_fd=directory_fd)
    except FileExistsError:
        if os.readlink(name, dir_fd=directory_fd) != str(target):
            raise ValueError(
                "Reserved workspace guidance link was replaced; refusing to overwrite it."
            )


def _asset_path(asset: dict[str, object]) -> str:
    asset_id = str(asset.get("asset_id") or "")
    asset_type = str(asset.get("asset_type") or "")
    expected = (
        f"guidance/{asset_id}.md"
        if asset_type == "instruction"
        else f"skills/{asset_id}/SKILL.md"
        if asset_type == "skill"
        else ""
    )
    supplied = str(asset.get("asset_path") or "")
    if not expected or supplied != expected:
        raise ValueError("Runtime asset path does not match its ID and type.")
    return _validated_relative_path(supplied)


def _validated_relative_path(value: str) -> str:
    path = Path(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("Runtime asset path is unsafe.")
    return path.as_posix()


def _atomic_text(target: Path, content: str) -> None:
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=target.parent, delete=False
    ) as handle:
        handle.write(content)
        temporary = Path(handle.name)
    temporary.replace(target)
