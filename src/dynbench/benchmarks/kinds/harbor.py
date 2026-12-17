"""``harbor``: tasks in the Harbor format (Terminal-Bench 2+/4.x, Terminal-Bench-Science, DeepSWE, SWE-bench Pro V2).

A Harbor task is a directory: ``task.toml`` (timeouts, resources, ``artifacts``, ``[verifier].environment_mode``),
``instruction.md``, ``environment/`` (Dockerfile + data, or a prebuilt image named in task.toml), ``tests/test.sh``
(writes ``/logs/verifier/reward.txt`` or ``reward.json``; ``tests/Dockerfile`` for a separate verifier) and
``solution/solve.sh``.

Catalog entry::

    "task_kind": "harbor",
    "harbor": {"dataset": "hf://datasets/harborframework/terminal-bench", "revision": "<commit>",
               "agent_network": "none", "verifier_network": "none", "command_timeout": 600}

tasks.jsonl rows: ``{"task_id", "payload": {"harbor_task": "tasks/<name>"},
"reference": {"harbor_task": "tasks/<name>", "tree_sha256": ..., "instruction_sha256": ...}}``. ``tree_sha256`` is the
sha256 of the task's file list (HF datasets) or the git tree id of the task directory (``git+https://`` datasets). Nothing of the task
is committed: the directory is fetched on first use from the pinned revision, every file checked against the
hash the dataset tree lists, and the whole tree against ``tree_sha256``. The agent works in the environment
image with ``tests/`` and ``solution/`` never copied in; it is then cut off and graded.

Built on the terminal kind: the same bash loop (or an injected harness), container limits, x86 emulation
handling and controls (no-op must fail, the upstream ``solve.sh`` must pass).
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path

from ...compose.assets import AssetError, _opener
from ..base import register, sha
from ...environments.swe_native import build_proxy_args, build_proxy_env
from ..images import context_digest
from .terminal import TerminalTask

HF = re.compile(r"hf://datasets/(?P<repo>.+)")
GIT = re.compile(r"git\+(?P<url>https://.+)")
REWARD_FILES = ("/logs/verifier/reward.txt", "/logs/verifier/reward.json")


MANIFEST_ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))


def _split_image_tag(image: str) -> tuple[str, str, str]:
    """Split ``[registry/]repo:tag`` into ``(registry, name, tag)`` per OCI rules."""
    if "@sha256:" in image or ":" not in image.rsplit("/", 1)[-1]:
        raise ValueError(f"image must be a tag: {image}")
    first, sep, rest = image.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        registry, name_tag = first, rest
    else:
        registry, name_tag = "docker.io", image
    name, tag = name_tag.rsplit(":", 1)
    if registry in ("docker.io", "index.docker.io"):
        registry = "registry-1.docker.io"
        if "/" not in name:
            name = "library/" + name
    return registry, name, tag


def _pin_digest(pin) -> str | None:
    digest = pin.get("digest") if isinstance(pin, dict) else pin
    if isinstance(digest, str) and digest.startswith("sha256:") and len(digest) > 7:
        return digest
    return None


def resolve_image_digest(image: str, opener=None, attempts: int = 4) -> dict:
    """Resolve ``registry/repo:tag`` through the OCI distribution API.

    Returns the index/manifest digest and platform manifest digests when the
    registry serves a multi-platform index.  The token exchange is anonymous.
    """
    registry, name, tag = _split_image_tag(image)
    base = f"https://{registry}/v2/{name}"
    opener = opener or _opener()

    def request(url, headers=None):
        for attempt in range(attempts):
            try:
                req = urllib.request.Request(url, headers=headers or {})
                with opener.open(req, timeout=60) as resp:
                    return resp.read(), resp.headers
            except urllib.error.HTTPError as e:
                if e.code == 401 or e.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                    raise
                time.sleep(2 ** attempt)
            except (urllib.error.URLError, OSError):
                if attempt == attempts - 1:
                    raise
                time.sleep(2 ** attempt)

    try:
        data, headers = request(f"{base}/manifests/{tag}", {"Accept": MANIFEST_ACCEPT})
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise AssetError(f"{image}: tag does not resolve ({e})") from e
        challenge = e.headers.get("WWW-Authenticate", "")
        params = dict(re.findall(r'(\w+)="([^"]+)"', challenge))
        realm = params.get("realm", "")
        if not realm:
            raise AssetError(f"{image}: 401 without Bearer realm") from e
        query = urllib.parse.urlencode({k: params[k] for k in ("service", "scope") if k in params})
        token_url = f"{realm}{'&' if '?' in realm else '?'}{query}" if query else realm
        token_data, _ = request(token_url)
        token_doc = json.loads(token_data)
        token = token_doc.get("token") or token_doc.get("access_token")
        if not token:
            raise AssetError(f"{image}: registry token response had no token") from e
        try:
            data, headers = request(
                f"{base}/manifests/{tag}",
                {"Authorization": f"Bearer {token}", "Accept": MANIFEST_ACCEPT},
            )
        except urllib.error.HTTPError as e2:
            raise AssetError(f"{image}: tag does not resolve ({e2})") from e2
    digest = headers.get("Docker-Content-Digest") or "sha256:" + hashlib.sha256(data).hexdigest()
    doc = json.loads(data)
    platforms = {}
    for m in doc.get("manifests", []):
        plat = m.get("platform") or {}
        os_name, arch = plat.get("os", ""), plat.get("architecture", "")
        if m.get("digest") and os_name and arch and os_name != "unknown" and arch != "unknown":
            key = f"{os_name}/{arch}" + (f"/{plat['variant']}" if plat.get("variant") else "")
            platforms[key] = m["digest"]
    return {"digest": digest, "platform_digests": platforms}


def pin_slice(tags, opener=None) -> dict:
    """Resolve every tag in a Harbor slice, failing clearly on missing tags."""
    pins = {}
    for tag in tags:
        try:
            pins[tag] = resolve_image_digest(tag, opener=opener)
        except Exception as e:
            raise ValueError(f"cannot resolve Harbor image tag {tag}: {e}") from e
    return pins


def _get(url: str, attempts: int = 4) -> bytes:
    """GET with retries: dataset hosts and proxies reset connections now and then."""
    from ...core.env import hf_auth
    for attempt in range(attempts):
        try:
            request = hf_auth(urllib.request.Request(url, headers={"User-Agent": "dynbench-harbor"}))
            with _opener().open(request, timeout=600) as r:
                return r.read()
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                raise
        except (urllib.error.URLError, OSError):
            if attempt == attempts - 1:
                raise
        time.sleep(2 ** attempt)
    raise AssetError(f"{url}: unreachable")


def tree(repo: str, revision: str, path: str) -> list[dict]:
    """Files under ``path`` at ``revision``: [{"path", "size", "sha256" (LFS) | "git_sha1"}], sorted."""
    url = f"https://huggingface.co/api/datasets/{repo}/tree/{revision}/{urllib.parse.quote(path)}?recursive=true"
    files = []
    for item in json.loads(_get(url)):
        if item.get("type") != "file":
            continue
        lfs = item.get("lfs") or {}
        files.append({"path": item["path"], "size": item.get("size"),
                      **({"sha256": lfs["oid"]} if lfs.get("oid") else {"git_sha1": item["oid"]})})
    return sorted(files, key=lambda f: f["path"])


def tree_digest(files: list[dict]) -> str:
    return sha("\n".join(f"{f['path']} {f.get('sha256') or f.get('git_sha1')}" for f in files))


def _verify(data: bytes, meta: dict) -> bool:
    if meta.get("sha256"):
        return hashlib.sha256(data).hexdigest() == meta["sha256"]
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == meta["git_sha1"]


def _git(checkout: Path, *args, timeout: int = 3600) -> str:
    import os
    import subprocess
    env = dict(os.environ)
    proxy = os.environ.get("DYNBENCH_DATA_PROXY")
    if proxy:
        env.update(HTTPS_PROXY=proxy, HTTP_PROXY=proxy)
    done = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True, env=env, timeout=timeout)
    if done.returncode != 0:
        raise AssetError(f"git {args[0]}: {done.stderr.strip()[-300:]}")
    return done.stdout


def git_checkout(state_dir: Path, url: str, commit: str) -> Path:
    """A shallow checkout of one commit, shared by every task of the dataset (process/thread-safe)."""
    import fcntl
    import shutil
    import tempfile
    parent = state_dir / "harbor-git" / re.sub(r"[^\w.-]+", "__", url)
    parent.mkdir(parents=True, exist_ok=True)
    checkout = parent / commit
    lock_path = parent / f".{commit}.lock"
    with lock_path.open("w", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        if not (checkout / ".git").exists():
            staging = Path(tempfile.mkdtemp(prefix=f".{commit}.tmp-", dir=parent))
            try:
                _git(staging, "init", "-q")
                _git(staging, "remote", "add", "origin", url)
                _git(staging, "fetch", "-q", "--depth", "1", "origin", commit)
                _git(staging, "checkout", "-q", "FETCH_HEAD")
                if checkout.exists():
                    shutil.rmtree(checkout)
                staging.replace(checkout)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                raise
    if _git(checkout, "rev-parse", "HEAD").strip() != commit:
        raise AssetError(f"{url}: checkout is not at {commit}")
    return checkout


def fetch_task(state_dir: Path, dataset: str, revision: str, task: str, pinned_tree: str) -> Path:
    """The task directory from the pinned revision, checked file by file (HF) or by git tree hash (git)."""
    if not task or Path(task).is_absolute() or ".." in Path(task).parts:
        raise AssetError(f"invalid harbor task path: {task!r}")
    if git := GIT.fullmatch(dataset):
        checkout = git_checkout(state_dir, git["url"], revision)
        tree_id = _git(checkout, "rev-parse", f"HEAD:{task}").strip()
        if tree_id != pinned_tree:
            raise AssetError(f"{task}: git tree {tree_id[:12]} does not match the pinned tree {pinned_tree[:12]}")
        return checkout / task
    match = HF.fullmatch(dataset)
    if not match:
        raise AssetError(f"harbor dataset {dataset!r}: hf://datasets/<repo> or git+https://<repo>")
    repo = match["repo"]
    base_dir = (state_dir / "harbor" / repo.replace("/", "__") / revision).resolve()
    target = (base_dir / task).resolve()
    if target == base_dir or not target.is_relative_to(base_dir):
        raise AssetError(f"harbor task path escapes target directory: {task!r}")
    marker = target / ".dynbench-tree"
    if marker.exists() and marker.read_text() == pinned_tree:
        return target
    state_dir.mkdir(parents=True, exist_ok=True)
    import fcntl
    lock_file = state_dir / f".harbor-{hashlib.sha256(f'{repo}:{revision}:{task}'.encode()).hexdigest()[:16]}.lock"
    with open(lock_file, "w") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if marker.exists() and marker.read_text() == pinned_tree:
            return target
        files = tree(repo, revision, task)
        if tree_digest(files) != pinned_tree:
            raise AssetError(f"{task}: the dataset tree at {revision[:12]} does not match the pinned tree_sha256")
        staging = Path(tempfile.mkdtemp(prefix=".harbor-", dir=state_dir))
        staging_resolved = staging.resolve()
        try:
            for meta in files:
                rel_meta = Path(meta["path"]).relative_to(task)
                if rel_meta.is_absolute() or ".." in rel_meta.parts:
                    raise AssetError(f"invalid remote harbor file path: {meta['path']!r}")
                out = (staging_resolved / rel_meta).resolve()
                if not out.is_relative_to(staging_resolved):
                    raise AssetError(f"harbor file path escapes staging dir: {meta['path']!r}")
                data = _get(f"https://huggingface.co/datasets/{repo}/resolve/{revision}/{urllib.parse.quote(meta['path'])}")
                if not _verify(data, meta):
                    raise AssetError(f"{meta['path']}: content does not match the dataset's hash")
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(data)
            (staging / ".dynbench-tree").write_text(pinned_tree)
            if target.exists():
                shutil.rmtree(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            staging.rename(target)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
    return target


COMPOSE_FILES = ("docker-compose.yaml", "docker-compose.yml", "compose.yaml", "compose.yml")


# Package installs that reach a public registry; the verifier runs with no network, so such a verifier always fails.
REGISTRY_INSTALL = re.compile(r"\b(pip3? install|uv (?:pip install|sync|add)|poetry install|npm (?:ci|install|i)|"
                              r"yarn install|pnpm install|apt-get install|apk add|cargo (?:install|fetch)|"
                              r"go (?:get|install|mod download))\b")
OFFLINE = re.compile(r"--no-index|--offline|--frozen-offline")


def unsupported(conf: dict, test_script: str, offline_reviewed: bool) -> str | None:
    """Why this framework cannot run a Harbor task here (None: it can). Used by the build scripts to choose the slice
    and at run time, so both agree. Compose stacks and service ``collect`` hooks are supported; GPU tasks need a
    GPU host; a verifier (``tests/test.sh``) that installs packages while grading needs egress (phase 4), unless a
    maintainer read it and found the install conditional (``harbor.offline_reviewed`` of the entry names the task
    with the reason, e.g. only when the agent changed the lockfile)."""
    if conf.get("environment", {}).get("gpus", 0):
        return "needs a GPU"
    if offline_reviewed:
        return None
    installs = sorted({m.group(1) for line in test_script.splitlines() if not line.lstrip().startswith("#")
                       and not OFFLINE.search(line) for m in REGISTRY_INSTALL.finditer(line)})
    if installs:
        return "verifier installs packages while grading (" + ", ".join(installs) + "): needs egress"
    return None


_HEREDOC_MARKER_RE = re.compile(
    r"(?<!<)<<-?(?!<)\s*(?:'([A-Za-z_][A-Za-z0-9_-]*)'|\"([A-Za-z_][A-Za-z0-9_-]*)\"|\\?([A-Za-z_][A-Za-z0-9_-]*))(?=\s|$|[;)>|&])"
)
_FROM_INSTRUCTION_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?(?:\s*(?:#.*)?)$",
    re.IGNORECASE,
)


def _ends_with_continuation(line: str, escape_char: str = "\\") -> tuple[bool, str]:
    trimmed = line.rstrip(" \t\r")
    count = 0
    pos = len(trimmed) - 1
    while pos >= 0 and trimmed[pos] == escape_char:
        count += 1
        pos -= 1
    if count % 2 == 1:
        return True, trimmed[:-1]
    return False, line


def _parse_dockerfile_froms(dockerfile_text: str) -> tuple[list[str], list[str]]:
    """Parse Dockerfile ``FROM`` instructions, tracking declared multi-stage ``AS`` names.

    Collapses backslash continuations and skips BuildKit/shell heredoc bodies (including
    ``COPY <<EOF /dest`` and ``RUN cat <<EOF > /dest``). Only ``scratch`` and previously
    declared stage names are exempt from ``@sha256:`` digest pinning; bare external images
    like ``FROM ubuntu`` or ``FROM python`` are flagged as unpinned.
    """
    raw_lines = dockerfile_text.splitlines()
    escape_char = "\\"
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if not stripped.startswith("#"):
            break
        m_esc = re.match(r"^#\s*escape\s*=\s*([\\`])\s*$", stripped, re.IGNORECASE)
        if m_esc:
            escape_char = m_esc.group(1)
            break

    stages: set[str] = set()
    bases: list[str] = []
    unpinned: list[str] = []
    heredoc_queue: list[str] = []
    buf: list[str] = []

    def _process_logical(full_line: str, line_idx: int) -> None:
        if re.match(r"^\s*(?:RUN|COPY)\b", full_line, re.IGNORECASE):
            for m_hd in _HEREDOC_MARKER_RE.finditer(full_line):
                delim = m_hd.group(1) or m_hd.group(2) or m_hd.group(3)
                if delim and any(raw_lines[j].strip() == delim for j in range(line_idx + 1, len(raw_lines))):
                    heredoc_queue.append(delim)
            return
        m = _FROM_INSTRUCTION_RE.match(full_line)
        if not m:
            return
        img, stage_name = m.group(1), m.group(2)
        bases.append(img)
        if img.lower() != "scratch" and img.lower() not in stages and "@sha256:" not in img:
            unpinned.append(img)
        if stage_name:
            stages.add(stage_name.lower())

    for idx, raw_line in enumerate(raw_lines):
        stripped = raw_line.strip()
        if heredoc_queue:
            if stripped == heredoc_queue[0]:
                heredoc_queue.pop(0)
            continue
        if not stripped or stripped.startswith("#"):
            # Dockerfile ignores blank lines and comments (including inside line continuations).
            continue
        continued, part = _ends_with_continuation(raw_line, escape_char)
        buf.append(part)
        if continued:
            continue
        full_line = " ".join(p.strip() for p in buf if p.strip())
        buf.clear()
        if full_line:
            _process_logical(full_line, idx)

    if buf:
        full_line = " ".join(p.strip() for p in buf if p.strip())
        if full_line:
            _process_logical(full_line, len(raw_lines))

    return bases, unpinned


def compose_file(task_dir: Path) -> Path | None:
    return next((task_dir / "environment" / n for n in COMPOSE_FILES if (task_dir / "environment" / n).exists()), None)


@register
class HarborTask(TerminalTask):
    name = "harbor"
    grader_id = "docker/harbor-verifier/v1"
    command_timeout = 600
    limits = {"cpus": 2, "memory": "4g", "pids": 1024}

    # ---- catalog
    def check_entry(self, root, entry) -> None:
        if not entry.get("tasks"):
            raise ValueError(f"{entry['benchmark_id']}: tasks file required")
        spec = entry.get("harbor") or {}
        dataset = str(spec.get("dataset", ""))
        if not (HF.fullmatch(dataset) or GIT.fullmatch(dataset)) or not re.fullmatch(r"[0-9a-f]{40}", str(spec.get("revision", ""))):
            raise ValueError(f"{entry['benchmark_id']}: harbor needs dataset hf://datasets/<repo> or git+https://<repo> "
                             "and a 40-hex revision")
        reviewed = spec.get("offline_reviewed", {})
        if not isinstance(reviewed, dict) or not all(isinstance(v, str) and v.strip() for v in reviewed.values()):
            raise ValueError(f"{entry['benchmark_id']}: harbor.offline_reviewed maps a task id to the reason its "
                             "verifier's package install does not need the network")

    def requirements(self, root, entry) -> dict:
        spec = entry["harbor"]
        return {"environment": self.environment, "dataset": f"{spec['dataset']}@{spec['revision']}",
                "agent_network": spec.get("agent_network", "none"), "verifier_network": spec.get("verifier_network", "none")}

    def question(self, payload: dict) -> str:
        return payload.get("instruction", "")

    # ---- task files
    def _task_dir(self, ctx, entry, record) -> Path:
        spec = entry["harbor"]
        ref = record.reference
        return ctx.cached("harbor-task:" + ref["harbor_task"] + ref["tree_sha256"], lambda: fetch_task(
            ctx.state_dir, spec["dataset"], spec["revision"], ref["harbor_task"], ref["tree_sha256"]))

    def config(self, ctx, entry, record) -> dict:
        task_dir = self._task_dir(ctx, entry, record)
        toml_path = task_dir / "task.toml"
        st = toml_path.stat()
        return ctx.cached(
            f"harbor-toml:{toml_path}:{st.st_mtime_ns}:{st.st_size}",
            lambda: tomllib.loads(toml_path.read_text(encoding="utf-8")),
        )

    def instruction(self, ctx, entry, record) -> str:
        text = (self._task_dir(ctx, entry, record) / "instruction.md").read_text(encoding="utf-8")
        if sha(text) != record.reference["instruction_sha256"]:
            raise ValueError(f"{record.task.task_id}: instruction.md does not match its pinned sha256")
        return text

    def _build(self, ctx, entry, record) -> dict:
        task_dir = self._task_dir(ctx, entry, record)
        reason = unsupported(self.config(ctx, entry, record), (task_dir / "tests" / "test.sh").read_text(encoding="utf-8"),
                             record.task.task_id in entry["harbor"].get("offline_reviewed", {}))
        if reason:
            raise ValueError(f"{record.task.task_id}: not runnable here: {reason}")
        conf = self.config(ctx, entry, record).get("environment", {})
        docker = self._docker(ctx)
        if compose_file(task_dir):
            return self._build_stack(ctx, entry, record, task_dir, conf)
        prebuilt = conf.get("docker_image") or conf.get("image")
        pins = record.reference.get("image_pins", {})
        if prebuilt:
            if "@sha256:" not in prebuilt:
                digest = _pin_digest(pins.get(prebuilt))
                if not digest:
                    raise ValueError(f"{record.task.task_id}: prebuilt image {prebuilt} is not pinned by digest")
                prebuilt = prebuilt.rsplit(":", 1)[0] + "@" + digest
            if docker("image", "inspect", prebuilt, check=False).returncode != 0:
                docker("pull", prebuilt, timeout=7200)
            image_id = docker("image", "inspect", "--format={{.Id}}", prebuilt).stdout.decode().strip()
            return {"image": prebuilt, "image_id": image_id, "context_sha256": None, "base_images": [prebuilt]}
        context = task_dir / "environment"
        tmp_context = None
        pinned_context = context
        try:
            if pins:
                tmp_context = Path(tempfile.mkdtemp(prefix=".harbor-build-", dir=ctx.state_dir))
                shutil.copytree(context, tmp_context, dirs_exist_ok=True)
                dockerfile = tmp_context / "Dockerfile"
                if dockerfile.exists():
                    text = dockerfile.read_text(encoding="utf-8")
                    for tag, pin in pins.items():
                        digest = _pin_digest(pin)
                        if digest:
                            text = re.sub(
                                rf"(?im)^(\s*FROM\s+(?:--platform=\S+\s+)?){re.escape(tag)}(\s+(?:AS\s+\S+\s*)?|\s*)$",
                                rf"\g<1>{tag.rsplit(':', 1)[0]}@{digest}\g<2>",
                                text,
                            )
                    dockerfile.write_text(text, encoding="utf-8")
                pinned_context = tmp_context
            bases, unpinned = _parse_dockerfile_froms((pinned_context / "Dockerfile").read_text(encoding="utf-8"))
            if not bases:
                raise ValueError(f"{record.task.task_id}: Dockerfile declares no FROM base image")
            if unpinned:
                raise ValueError(f"{record.task.task_id}: base images not pinned by digest: {unpinned}")
            digest = context_digest(pinned_context)
            tag = f"dynbench-harbor/{record.reference['harbor_task'].rsplit('/', 1)[-1]}:{digest[:12]}"
            if docker("image", "inspect", tag, check=False).returncode != 0:
                docker("build", "-q", "--network", "host", *build_proxy_args(), "-t", tag, str(pinned_context),
                       timeout=int(conf.get("build_timeout_sec", 1800)) + 600)
            image_id = docker("image", "inspect", "--format={{.Id}}", tag).stdout.decode().strip()
            return {"image": tag, "image_id": image_id, "context_sha256": digest, "base_images": bases}
        finally:
            if tmp_context is not None:
                shutil.rmtree(tmp_context, ignore_errors=True)

    # ---- multi-service stacks (docker compose)
    def _stack_override(self, ctx, task_dir: Path, tags: dict, name: str | None = None, limits: dict | None = None) -> Path:
        """Our compose override: main built from environment/ (Harbor's convention), every built service tagged so
        any project reuses the images, the default network internal (no egress), and the agent container named."""
        # Built services build like the single-image build: host network, DYNBENCH_BUILD_PROXY as build args.
        proxy = build_proxy_env()
        build = {"network": "host", **({"args": proxy, "extra_hosts": ["host.docker.internal:host-gateway"]} if proxy else {})}
        services = {service: {"image": tag, "build": dict(build)} for service, tag in tags.items()}
        # Absolute context: compose resolves a relative one against the directory of the file that names it.
        services.setdefault("main", {})["build"] = {**build, "context": str((task_dir / "environment").resolve())}
        if name:
            services["main"]["container_name"] = name
        if limits:
            services["main"].update(cpus=float(limits["cpus"]), mem_limit=limits["memory"])
        override = {"services": services, "networks": {"default": {"internal": True}}}
        # Kept out of the task directory, whose content hash names the built images.
        path = ctx.state_dir / "harbor-overrides" / f"{sha(json.dumps(override, sort_keys=True))[:16]}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(override), encoding="utf-8")
        return path

    def _compose(self, ctx, task_dir: Path, project: str, override: Path, *args, timeout: int = 1800, check=True):
        docker = self._docker(ctx)
        return docker("compose", "--project-directory", str(task_dir / "environment"), "-p", project,
                      "-f", str(compose_file(task_dir)), "-f", str(override), *args, timeout=timeout, check=check)

    def _build_stack(self, ctx, entry, record, task_dir: Path, conf: dict) -> dict:
        if entry["harbor"].get("agent_network", "none") != "none":
            raise ValueError(f"{record.task.task_id}: a compose stack runs on its own internal network; "
                             "harbor.agent_network applies to single-container tasks")
        docker = self._docker(ctx)
        env_dir = task_dir / "environment"
        digest = context_digest(env_dir)
        task = record.reference["harbor_task"].rsplit("/", 1)[-1]
        # Which services build from a context (main always does): read the stack through compose itself.
        probe = self._stack_override(ctx, task_dir, {"main": f"dynbench-harbor/{task}-main:{digest[:12]}"})
        config = json.loads(self._compose(ctx, task_dir, "dynbench-probe", probe, "config", "--format", "json").stdout)
        tags, bases, unpinned = {}, [], []
        for service, spec in config["services"].items():
            if spec.get("build") or service == "main":
                tags[service] = f"dynbench-harbor/{task}-{service}:{digest[:12]}"
                build = spec.get("build") or {"context": str(env_dir.resolve())}
                context = Path(build.get("context", str(env_dir.resolve())))
                dockerfile = (context if context.is_absolute() else env_dir.resolve() / context) / build.get("dockerfile", "Dockerfile")
                df_bases, df_unpinned = _parse_dockerfile_froms(dockerfile.read_text(encoding="utf-8"))
                if not df_bases:
                    raise ValueError(f"{record.task.task_id}: Dockerfile for service {service!r} declares no FROM base image")
                bases += df_bases
                unpinned += df_unpinned
            else:
                img = str(spec.get("image") or "")
                bases.append(img)
                if "@sha256:" not in img:
                    unpinned.append(img)
        if unpinned:
            raise ValueError(f"{record.task.task_id}: stack images not pinned by digest: {unpinned}")
        override = self._stack_override(ctx, task_dir, tags)
        if any(docker("image", "inspect", tag, check=False).returncode != 0 for tag in tags.values()):
            self._compose(ctx, task_dir, "dynbench-build", override, "build", timeout=int(conf.get("build_timeout_sec", 1800)) + 1200)
        for service, spec in config["services"].items():
            if service not in tags and docker("image", "inspect", spec["image"], check=False).returncode != 0:
                docker("pull", spec["image"], timeout=3600)
        stack = {"task_dir": str(task_dir), "tags": tags, "services": sorted(config["services"])}
        key = "compose:" + digest
        ctx._cache["harbor-stack:" + key] = stack
        return {"image": f"compose:{task}", "image_id": key, "context_sha256": digest, "base_images": sorted(set(bases)),
                "stack": stack["services"]}

    def _stack_of(self, ctx, name: str) -> dict | None:
        return ctx._cache.get("harbor-running:" + name)

    def task_image(self, ctx, entry, record) -> dict:
        def build():
            from ...environments.profiles import resolve_profile
            prof = resolve_profile(ctx.state_dir, "harbor", ctx.options.get("env_profile") or "auto")
            built = {
                **self._build(ctx, entry, record),
                "limits": self.task_limits(ctx, self.config(ctx, entry, record)),
                "agent_network": entry["harbor"].get("agent_network", "none"),
                "env_profile_selected": prof["selected"],
                "env_profile_status": prof["status"],
            }
            ctx._cache["harbor-net:" + built["image_id"]] = built["agent_network"]
            return built
        return ctx.cached(f"harbor-image:{entry['benchmark_id']}:{record.task.task_id}", build)

    def _environment(self, info: dict, ctx=None) -> dict:
        env = super()._environment(info, ctx)
        env["network"] = info.get("agent_network", "none")
        if info.get("env_profile_selected"):
            env["env_profile_selected"] = info["env_profile_selected"]
            env["env_profile_status"] = info["env_profile_status"]
        return env

    def prepare(self, ctx, entry, records) -> dict:
        from ...execution.locality import parallel_prepare_records, resolve_prepare_jobs
        jobs = resolve_prepare_jobs(ctx, len(records))
        images, failed = parallel_prepare_records(
            records,
            lambda r: self.task_image(ctx, entry, r),
            max_workers=jobs,
        )
        return {"benchmark_id": entry["benchmark_id"], "prepared": not failed, "images": images, "failed": failed}

    def _start(self, ctx, image_id: str, name: str, network: str = "none", platform: str | None = None,
               limits: dict | None = None) -> None:
        if image_id.startswith("compose:"):
            stack = ctx._cache["harbor-stack:" + image_id]
            task_dir = Path(stack["task_dir"])
            project = "dynbench-" + name.rsplit("-", 1)[-1]
            override = self._stack_override(ctx, task_dir, stack["tags"], name, limits or self.limits)
            ctx._cache["harbor-running:" + name] = {**stack, "project": project, "override": str(override)}
            # --wait: every service healthy, one-shot services (seeders) completed, before the agent's clock starts.
            self._compose(ctx, task_dir, project, override, "up", "-d", "--no-build", "--wait", timeout=3600)
            return
        if network == "none":
            network = ctx._cache.get("harbor-net:" + image_id) or "none"
        super()._start(ctx, image_id, name, network=network, platform=platform, limits=limits)

    def task_limits(self, ctx, conf: dict) -> dict:
        """The task's own cpus / memory (task.toml [environment]), capped at what the Docker host has."""
        def host():
            raw = self._docker(ctx)("info", "--format", "{{.NCPU}} {{.MemTotal}}").stdout.decode().split()
            return int(raw[0]), int(raw[1]) // (1 << 20)
        cpus, memory = ctx.cached("docker-host-size", host)
        env = conf.get("environment", {})
        req_cpus = float(env.get("cpus", self.limits["cpus"]))
        eff_cpus = max(1, min(cpus, int(req_cpus) if req_cpus >= 1 else 1))
        req_mem = int(env.get("memory_mb", 4096))
        eff_mem = max(512, min(max(512, memory - 512), req_mem))
        return {"cpus": eff_cpus, "memory": f"{eff_mem}m", "pids": self.limits["pids"]}

    # ---- episode: the instruction comes from the fetched task
    def run_task(self, ctx, entry, record, model) -> dict:
        record = self._with_instruction(ctx, entry, record)
        return super().run_task(ctx, entry, record, model)

    def injected_instruction(self, ctx, entry, record) -> str:
        return self.instruction(ctx, entry, record)

    def _with_instruction(self, ctx, entry, record):
        import dataclasses
        task = dataclasses.replace(record.task, payload={**record.task.payload,
                                                         "instruction": self.instruction(ctx, entry, record)})
        return dataclasses.replace(record, task=task)

    # ---- verification
    def _reward(self, ctx, name: str) -> tuple[float | None, str]:
        docker = self._docker(ctx)
        for path in REWARD_FILES:
            done = docker("exec", name, "cat", path, check=False)
            if done.returncode == 0:
                text = (done.stdout or b"").decode("utf-8", "replace").strip()
                try:
                    value = json.loads(text) if path.endswith(".json") else float(text)
                except ValueError:
                    return None, path
                if isinstance(value, dict):
                    value = value.get("reward", value.get("score"))
                return (float(value) if isinstance(value, (int, float)) else None), path
        return None, ""

    def _grade_container(self, ctx, entry, record, name: str) -> dict:
        docker = self._docker(ctx)
        task_dir = self._task_dir(ctx, entry, record)
        conf = self.config(ctx, entry, record)
        verifier = conf.get("verifier", {})
        timeout = self.scaled(ctx, int(float(verifier.get("timeout_sec", 600))))
        target, started = name, time.time()
        separate = verifier.get("environment_mode") == "separate" and (task_dir / "tests" / "Dockerfile").exists()
        if separate:
            digest = context_digest(task_dir / "tests")
            tag = f"dynbench-harbor-verifier/{record.reference['harbor_task'].rsplit('/', 1)[-1]}:{digest[:12]}"
            if docker("image", "inspect", tag, check=False).returncode != 0:
                docker("build", "-q", "--network", "host", *build_proxy_args(), "-t", tag, str(task_dir / "tests"), timeout=7200)
            target = name + "-verifier"
            network = entry["harbor"].get("verifier_network", "none")
            limits = self.task_limits(ctx, {"environment": verifier.get("environment", conf.get("environment", {}))})
            docker("run", "-d", "--name", target, "--init", "--network", network, "--security-opt=no-new-privileges",
                   "--cpus", str(limits["cpus"]), "--memory", limits["memory"], tag, "sleep", "infinity", timeout=300)
        try:
            if separate:
                stack = self._stack_of(ctx, name)
                for hook in verifier.get("collect", []):
                    # Service-side evidence first (e.g. a Kafka snapshot), as upstream does before copying artifacts.
                    self._compose(ctx, Path(stack["task_dir"]), stack["project"], Path(stack["override"]), "exec", "-T",
                                  hook["service"], "sh", "-c", hook["command"],
                                  timeout=int(float(hook.get("timeout_sec", 120))) + 30, check=False)
                for artifact in conf.get("artifacts", []):
                    # A tar stream keeps the artifact's own name: copying a directory onto an existing one with a
                    # path argument would nest it (/app/app/0) and the verifier would grade the image's copy.
                    source = name
                    if isinstance(artifact, dict):
                        ids = self._compose(ctx, Path(stack["task_dir"]), stack["project"], Path(stack["override"]),
                                            "ps", "-q", artifact["service"]).stdout.decode().split()
                        source, artifact = ids[0], artifact["source"]
                    path = Path(artifact.rstrip("/"))
                    out = docker("cp", f"{source}:{path}", "-", check=False)
                    if out.returncode == 0:
                        docker("exec", target, "rm", "-rf", str(path), check=False)
                        docker("exec", target, "mkdir", "-p", str(path.parent), check=False)
                        docker("cp", "-", f"{target}:{path.parent}", input_bytes=out.stdout)
            # The agent had root in its container: drop anything it may have planted where the tests go (fused single exec).
            docker("exec", target, "sh", "-c", "rm -rf /tests /logs/verifier && mkdir -p /logs/verifier", check=False)
            docker("cp", str(task_dir / "tests"), f"{target}:/tests")
            agent_net = entry["harbor"].get("agent_network", "none")
            verifier_net = entry["harbor"].get("verifier_network", "none")
            if separate:
                grader_network = verifier_net
            elif agent_net != "none" and verifier_net == "none":
                disc = docker("network", "disconnect", "-f", agent_net, name, check=False)
                grader_network = "none" if disc.returncode == 0 else agent_net
            else:
                grader_network = agent_net
            try:
                verifier_env = dict(verifier.get("env", {}))
                if grader_network == "none":
                    verifier_env.setdefault("npm_config_offline", "true")
                    test_cmd = (
                        "bash",
                        "-c",
                        'if command -v node >/dev/null 2>&1 && '
                        '[ "$(node -p \'parseInt(process.versions.node,10)\' 2>/dev/null || echo 0)" -ge 18 ]; then '
                        'case " ${NODE_OPTIONS:-} " in *"--dns-result-order"*) ;; '
                        '*) export NODE_OPTIONS="${NODE_OPTIONS:+$NODE_OPTIONS }--dns-result-order=ipv4first" ;; esac; '
                        'fi; exec bash /tests/test.sh',
                    )
                else:
                    test_cmd = ("bash", "/tests/test.sh")
                env = [a for k, v in verifier_env.items() for a in ("-e", f"{k}={v}")]
                done = docker("exec", *env, target, "timeout", "-k", "5", str(timeout), *test_cmd,
                              timeout=timeout + 60, check=False)
                output, code = ((done.stdout or b"") + (done.stderr or b"")).decode("utf-8", "replace"), done.returncode
            except (OSError, subprocess.SubprocessError):
                output, code = "", None
            if code is None:
                return {
                    "grader_status": "grader_timeout",
                    "grader_executed_in_docker": False,
                    "grader_exit_code": None,
                    "grader_seconds": round(time.time() - started, 2),
                    "grader_output_sha256": sha(output),
                    "verifier_mode": "separate" if separate else "shared",
                    "reward": None,
                    "reward_file": "",
                    "grader_network": grader_network,
                    "passed": None,
                }
            reward, source = self._reward(ctx, target)
        finally:
            if separate:
                docker("rm", "-f", "-v", target, timeout=60, check=False)
        return {"grader_status": "completed" if reward is not None else "no_reward",
                "grader_executed_in_docker": code is not None, "grader_exit_code": code,
                "grader_seconds": round(time.time() - started, 2), "grader_output_sha256": sha(output),
                "verifier_mode": "separate" if separate else "shared", "reward": reward, "reward_file": source,
                "grader_network": grader_network,
                "passed": None if reward is None else reward >= 1.0}

    def _stop(self, ctx, name: str) -> None:
        stack = ctx._cache.pop("harbor-running:" + name, None)
        if stack:
            self._compose(ctx, Path(stack["task_dir"]), stack["project"], Path(stack["override"]), "down", "-v",
                          "--remove-orphans", timeout=600, check=False)
            return
        super()._stop(ctx, name)

    # ---- controls: no-op must not pass; the upstream solve.sh must
    def _control(self, ctx, entry, record, control: str) -> dict:
        import uuid
        info = self.task_image(ctx, entry, record)
        name = "dynbench-harbor-" + sha(f"{ctx.stamp}{control}{record.task.task_id}{uuid.uuid4().hex[:8]}")[:16]
        self._start(ctx, info["image_id"], name, platform=info.get("platform"), limits=info.get("limits"))
        oracle = None
        try:
            if control == "oracle":
                solution = self._task_dir(ctx, entry, record) / "solution"
                self._docker(ctx)("cp", str(solution), f"{name}:/solution")
                result = self._exec(ctx, name, "bash /solution/solve.sh", self.scaled(ctx, 3600))
                oracle = {"exit_code": result["exit_code"], "solution_sha256": context_digest(solution)}
            grading = self._grade_container(ctx, entry, record, name)
        finally:
            self._stop(ctx, name)
        expected = control == "oracle"
        return {"control": control, "task_id": record.task.task_id, "expected_pass": expected,
                "observed_pass": grading["passed"], "ok": grading["passed"] is expected and grading["grader_executed_in_docker"],
                "oracle": oracle, **{k: v for k, v in grading.items() if k != "passed"}}


def build_tasks(dataset: str, revision: str, root: str = "tasks", names: list[str] | None = None,
                state_dir: Path | None = None) -> list[dict]:
    """tasks.jsonl rows for a Harbor dataset at a pinned revision (used by the onboarding build scripts)."""
    if git := GIT.fullmatch(dataset):
        checkout = git_checkout(state_dir or Path(".local"), git["url"], revision)
        rows = []
        for line in sorted(_git(checkout, "ls-tree", "-r", "-d", "--name-only", f"HEAD:{root}").splitlines()):
            path = f"{root}/{line}"
            if not (checkout / path / "task.toml").exists() or (names and line.rsplit("/", 1)[-1] not in names):
                continue
            instruction = (checkout / path / "instruction.md").read_text(encoding="utf-8")
            rows.append({"task_id": f"{git['url'].rstrip('/').rsplit('/', 1)[-1]}:{line}",
                         "payload": {"harbor_task": path},
                         "reference": {"harbor_task": path, "tree_sha256": _git(checkout, "rev-parse", f"HEAD:{path}").strip(),
                                       "instruction_sha256": sha(instruction)}})
        return rows
    repo = HF.fullmatch(dataset)["repo"]
    rows = []
    listing = json.loads(_get(f"https://huggingface.co/api/datasets/{repo}/tree/{revision}/{urllib.parse.quote(root)}"))
    for item in sorted(listing, key=lambda x: x["path"]):
        if item.get("type") != "directory" or (names and item["path"].rsplit("/", 1)[-1] not in names):
            continue
        files = tree(repo, revision, item["path"])
        meta = {f["path"]: f for f in files}
        instruction = _get(f"https://huggingface.co/datasets/{repo}/resolve/{revision}/"
                           f"{urllib.parse.quote(item['path'] + '/instruction.md')}").decode("utf-8")
        if not _verify(instruction.encode("utf-8"), meta[item["path"] + "/instruction.md"]):
            raise AssetError(f"{item['path']}/instruction.md does not match the dataset hash")
        rows.append({"task_id": f"{repo.rsplit('/', 1)[-1]}:{item['path'].rsplit('/', 1)[-1]}",
                     "payload": {"harbor_task": item["path"]},
                     "reference": {"harbor_task": item["path"], "tree_sha256": tree_digest(files),
                                   "instruction_sha256": sha(instruction), "files": len(files),
                                   "bytes": sum(f.get("size") or 0 for f in files)}})
    return rows
