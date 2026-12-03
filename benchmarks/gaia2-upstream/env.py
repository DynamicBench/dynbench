"""GAIA2 multi-app agent sandbox backed by Meta's official ``gaia2-cli`` & ``gaia2-core``.

Loads any sanitized (oracle-stripped) GAIA2 scenario JSON from ``task["assets"]["scenario_state"]``,
initializes per-app state under writable ``/tmp/gaia2-state`` (zero-copy symlinking backing files
from read-only ``/opt/gaia2_filesystem`` so 298 files consume <50 KB of tmpfs), and exposes all
official GAIA2 CLI apps (``calendar``, ``contacts``, ``emails``, ``messages``, ``chats``,
``rent_a_flat``, ``city``, ``cabs``, ``shopping``, ``cloud_drive``) as native OpenAI-compatible
tools running in-process inside an offline ``--network none --read-only`` Docker container.
"""
from __future__ import annotations

import copy
import importlib
import json
import os
import shutil
from pathlib import Path

from click.testing import CliRunner

STATE_DIR = Path("/tmp/gaia2-state")
SCENARIO_FILE = Path("/tmp/gaia2-scenario.json")
FS_BACKING_DIR = os.environ.get("GAIA2_FS_BACKING_DIR", "/opt/gaia2_filesystem")
MAX_TOOL_OUTPUT_CHARS = 16000


def _unwrap_scenario(raw) -> dict:
    if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
        return copy.deepcopy(raw[0])
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, str):
        return json.loads(raw)
    raise ValueError(f"unexpected scenario_state asset type: {type(raw).__name__}")


def _init_filesystem_symlinks(files_app_state: dict, state_dir: Path, fs_backing_dir: str) -> int:
    """Populate ``<state_dir>/filesystem/`` via symlinks to read-only ``/opt/gaia2_filesystem``."""
    fs_root = state_dir / "filesystem"
    fs_root.mkdir(parents=True, exist_ok=True)
    files_tree = files_app_state.get("files") or {}
    linked = 0

    def _walk(node: dict, parent: Path) -> None:
        nonlocal linked
        for child in node.get("children") or []:
            name = child.get("name") or ""
            if not name or "/" in name or name in (".", ".."):
                continue
            current = parent / name
            if child.get("type", "file") == "directory":
                current.mkdir(parents=True, exist_ok=True)
                _walk(child, current)
            else:
                current.parent.mkdir(parents=True, exist_ok=True)
                real_path = child.get("real_path")
                src = os.path.join(fs_backing_dir, real_path) if (real_path and fs_backing_dir) else None
                if current.exists() or current.is_symlink():
                    current.unlink()
                if src and os.path.isfile(src):
                    os.symlink(src, current)
                    linked += 1
                else:
                    current.touch()

    if files_tree:
        _walk(files_tree, fs_root)
    return linked


class Environment:
    def __init__(self, task: dict):
        # Configure env vars BEFORE importing gaia2_cli.apps.* so Files/_FS_ROOT resolves to /tmp.
        if STATE_DIR.exists():
            shutil.rmtree(STATE_DIR)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        Path("/tmp/attachments").mkdir(parents=True, exist_ok=True)
        os.environ["GAIA2_STATE_DIR"] = str(STATE_DIR)
        os.environ["GAIA2_FS_ROOT"] = str(STATE_DIR / "filesystem")
        os.environ["GAIA2_FS_BACKING_DIR"] = FS_BACKING_DIR

        scenario = _unwrap_scenario(task["assets"]["scenario_state"])
        # Defense in depth: ensure no oracle events exist in the sandbox scenario JSON.
        scenario.pop("events", None)
        scenario.pop("execution_trace", None)

        # Separate Files app so init_cmd does not copy 247 MB into 64 MB /tmp tmpfs;
        # we materialize Files via fast symlinks to read-only /opt/gaia2_filesystem.
        apps = scenario.get("apps") or []
        files_states: list[dict] = []
        non_fs_apps: list[dict] = []
        for app in apps:
            if isinstance(app, dict) and app.get("name") in ("Files", "CloudDrive", "SandboxLocalFileSystem", "VirtualFileSystem"):
                files_states.append(app.get("app_state") or {})
            else:
                non_fs_apps.append(app)

        SCENARIO_FILE.write_text(
            json.dumps({**scenario, "apps": non_fs_apps}, ensure_ascii=False),
            encoding="utf-8",
        )

        import gaia2_cli.shared as shared_mod
        from gaia2_cli.app_registry import CLI_TO_MODULE, resolve_scenario_tools
        from gaia2_cli.init_cmd import main as init_main

        self._shared = shared_mod
        self._runner = CliRunner()

        # Run official gaia2-init for all JSON-backed apps.
        res = self._runner.invoke(
            init_main,
            ["--scenario", str(SCENARIO_FILE), "--state-dir", str(STATE_DIR)],
            catch_exceptions=False,
        )
        if res.exit_code != 0:
            raise RuntimeError(f"gaia2-init failed ({res.exit_code}): {res.output[:500]}")

        # Restore full app list on disk for resolve_scenario_tools and symlink Files backing store.
        SCENARIO_FILE.write_text(json.dumps(scenario, ensure_ascii=False), encoding="utf-8")
        self._linked_files = 0
        for fs_state in files_states:
            self._linked_files += _init_filesystem_symlinks(fs_state, STATE_DIR, FS_BACKING_DIR)

        # Reset cached app_class_map so shared.set_app reloads freshly written app_class_map.json.
        shared_mod._APP_CLASS_MAP = None

        resolved = resolve_scenario_tools(str(SCENARIO_FILE))
        self._app_modules: dict[str, object] = {}
        self.tools: list[dict] = []

        for cli_name, desc in sorted((resolved.get("tools") or {}).items()):
            mod_path = CLI_TO_MODULE.get(cli_name)
            if not mod_path:
                continue
            mod = importlib.import_module(mod_path)
            tool_name = cli_name.replace("-", "_")
            self._app_modules[tool_name] = mod
            subcommands = sorted(getattr(mod.cli, "commands", {}).keys())
            sub_preview = ", ".join(subcommands)
            self.tools.append(
                {
                    "name": tool_name,
                    "description": (
                        f"GAIA2 {desc} CLI (`{cli_name}`). "
                        f"Subcommands: {sub_preview}. "
                        f"Pass CLI arguments in `args`, e.g. ['<subcommand>', '--help'] to inspect options."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "args": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    f"Command-line arguments passed to `{cli_name}` "
                                    "(e.g. ['--help'] or ['<subcommand>', '--option', 'value'])."
                                ),
                            }
                        },
                        "required": ["args"],
                    },
                }
            )

        self._calls_made = 0
        self._apps_used: list[str] = []

    def call(self, name: str, arguments: dict) -> str:
        mod = self._app_modules.get(name)
        if mod is None:
            raise ValueError(f"unknown GAIA2 app tool {name!r}; available: {sorted(self._app_modules)}")
        raw_args = (arguments or {}).get("args")
        if raw_args is None:
            args = ["--help"]
        elif isinstance(raw_args, str):
            args = raw_args.split()
        elif isinstance(raw_args, list):
            args = [str(a) for a in raw_args]
        else:
            raise ValueError(f"args must be a list of strings, got {type(raw_args).__name__}")

        self._calls_made += 1
        if name not in self._apps_used:
            self._apps_used.append(name)

        # Ensure module-global active app name in gaia2_cli.shared matches the invoked app.
        self._shared._APP_CLASS_MAP = None
        app_name = getattr(mod, "APP_NAME", "")
        if app_name:
            self._shared.set_app(app_name)

        result = self._runner.invoke(mod.cli, args, catch_exceptions=True)
        output = (result.output or "").strip()
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            err_msg = f"{type(result.exception).__name__}: {result.exception}"
            output = f"{output}\n{err_msg}".strip() if output else err_msg
        if len(output) > MAX_TOOL_OUTPUT_CHARS:
            output = output[:MAX_TOOL_OUTPUT_CHARS] + "\n... [truncated; use filters/limits to narrow results]"
        if result.exit_code != 0 and not output:
            return f"Command exited with status {result.exit_code}. Run with ['--help'] to see usage."
        return output or "(no output)"

    def state(self) -> dict:
        return {
            "calls_made": self._calls_made,
            "apps_used": list(self._apps_used),
            "linked_files": self._linked_files,
            "available_apps": sorted(self._app_modules.keys()),
        }
