"""Content-addressed, offline Python environments for reviewed tool-server recipes."""
from __future__ import annotations

import sys
from pathlib import Path

from ..core.contracts import DependencyUnavailable
from ..core.io import digest, file_digest
from ..core.resources import asset_cache_dir
from ..execution.nondocker import NonDockerSandboxBackend, runtime_digest
from .profiles import resolve_profile

RECIPES = {"tau2-bench-upstream": "tau2_data", "gaia2-upstream": "gaia2_filesystem"}
SITE_PACKAGES = "/usr/local/lib/python3.12/site-packages"


def tree_digest(root: Path) -> str:
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("Invalid object in agent environment")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = file_digest(path)
    return digest(files)


def recipe_digest(root: Path, bid: str) -> str:
    recipe = root / "benchmarks" / bid
    return digest({"benchmark_id": bid, "python": sys.version, "bytecode": "checked-hash",
                   "files": {name: file_digest(recipe / name) for name in (
                       "requirements-nondocker.txt", "env/Dockerfile", "env/tool_server.py", "env.py", "source.json")}})


def cache_dir(state_dir, bid, key):
    return Path(state_dir) / "images" / "agent-nondocker" / bid / key


def agent_profile(ctx, entry):
    """Freeze one resolution per run, including across parallel tasks, resume and controls."""
    requested = ctx.options.get("env_profile") or "auto"
    interaction = (entry.get("composition") or {}).get("interaction") or {}
    if requested == "official" or interaction.get("type") != "tools" or not interaction.get("environment"):
        return None
    bid = entry["benchmark_id"]
    if bid not in RECIPES:
        if requested == "lite":
            raise ValueError(f"No reviewed lite tool environment for {bid}")
        return None

    def resolve():
        recipe = ctx.root / "benchmarks" / bid
        key = recipe_digest(ctx.root, bid)
        directory = cache_dir(ctx.state_dir, bid, key)
        manifest = directory / "manifest.sha256"
        if not manifest.is_file():
            if requested == "auto":
                return None
            raise DependencyUnavailable(f"Prepare {bid} with scripts/host/prepare_agent.py before running lite")
        tree = manifest.read_text().strip()
        identity = digest({"recipe": key, "runtime": runtime_digest(), "tree": tree,
                           "composition": entry["composition"]})
        profile = resolve_profile(ctx.state_dir, "composed-agent", requested, fingerprint=identity)
        if profile["selected"] != "agent-nondocker":
            return None
        if interaction["environment"]["sha256"] != file_digest(recipe / "env.py"):
            raise ValueError("The environment script does not match the reviewed recipe")
        check = ctx.cached("agent:capabilities", NonDockerSandboxBackend().check)
        if not check["ready"]:
            if requested == "auto":
                return None
            raise DependencyUnavailable("Agent sandbox unavailable: " + ", ".join(check["missing"]))
        if tree_digest(directory / "root") != tree:
            raise ValueError("Prepared agent environment manifest mismatch")
        return {"env_profile": profile["status"], "env_fingerprint": identity,
                "script_sha256": interaction["environment"]["sha256"],
                "asset_root": asset_cache_dir(ctx.root, ctx.state_dir).resolve(),
                "mounts": {"/opt/tool_server.py": recipe / "env/tool_server.py",
                           SITE_PACKAGES: directory / "root/packages",
                           "/opt/" + RECIPES[bid]: directory / "root/data"}}

    return ctx.cached(f"agent:{bid}:{requested}:{digest(entry['composition'])}", resolve)


def agent_fields(ctx, entry):
    profile = agent_profile(ctx, entry)
    return {k: profile[k] for k in ("env_profile", "env_fingerprint")} if profile else {}


def protocol_environment(ctx, entry):
    fields = agent_fields(ctx, entry)
    if fields:
        return fields["env_profile"] + ":" + fields["env_fingerprint"]
    return str(ctx.options.get("env_profile") or "auto")
