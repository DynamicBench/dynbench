"""Internalize SWE-bench's official images: rebuild them natively for this host, aligned to the official ones.

The official per-instance images (``swebench/sweb.eval.x86_64.<id>``) exist for x86_64 only. On any other
architecture we rebuild them from SWE-bench's *own* recipe (``swebench`` 4.1.0 ``make_test_spec(arch=...)``:
the arm64 recipe differs from x86_64 only in the base platform and the Miniconda installer), then pull
the result into line with the official image:

1. ``official_manifest``: read the official image (emulated if need be) - OS version, the testbed's exact
   Python version, ``pip freeze`` (non-editable), conda package list, and the repository tree hash.
2. ``build``: base -> env -> align -> instance layers. The env layer pins Python to the official exact version;
   the align layer installs the official ``pip freeze`` with ``--no-deps``. Env layers are shared by every
   instance with the same env key, so later instances build in seconds.
3. ``compare``: the native manifest against the official one. Any difference is listed, never hidden.
4. Behavioural parity (``SWEPatchTask.parity``): the gold and the empty patch graded on both images must give
   the same status for every FAIL_TO_PASS and PASS_TO_PASS test.

Only an image that passes both is recorded as ``aligned`` in ``<state>/images/swe-native.json``; task runs
use it by default (``--swe-images auto``) and fall back to the official image (emulated) otherwise.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from ..core.io import digest

SWEBENCH_VERSION = "4.1.0"
REGISTRY = Path("images") / "swe-native.json"
ACTIVATE = "source /opt/miniconda3/bin/activate >/dev/null 2>&1; conda activate testbed >/dev/null 2>&1; "


def host_arch(docker) -> str:
    raw = docker("info", "--format", "{{.Architecture}}").stdout.decode().strip().lower()
    return {"aarch64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}.get(raw, raw)


def test_spec(instance: dict, arch: str):
    try:
        from swebench.harness.test_spec.test_spec import make_test_spec
    except ImportError as error:  # optional dependency
        raise RuntimeError(f"building native SWE-bench images needs swebench=={SWEBENCH_VERSION} "
                           "(pip install 'dynbench[swe]')") from error
    return make_test_spec(instance, arch=arch)


def build_proxy_env() -> dict[str, str]:
    """The proxy build args from ``DYNBENCH_BUILD_PROXY`` (e.g. http://host.docker.internal:7890); {} when unset."""
    proxy = os.environ.get("DYNBENCH_BUILD_PROXY")
    if not proxy:
        return {}
    # Hosts reachable directly (package mirrors) can bypass the proxy: DYNBENCH_BUILD_NO_PROXY=a,b,...
    bypass = ",".join(["localhost", "127.0.0.1", *[h for h in os.environ.get("DYNBENCH_BUILD_NO_PROXY", "").split(",") if h]])
    return {"HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "https_proxy": proxy, "http_proxy": proxy,
            "NO_PROXY": bypass, "no_proxy": bypass}


def build_proxy_args() -> list[str]:
    """``docker build`` flags for builds behind a proxy (``build_proxy_env``)."""
    env = build_proxy_env()
    return ["--add-host", "host.docker.internal:host-gateway",
            *[a for key, value in env.items() for a in ("--build-arg", f"{key}={value}")]] if env else []


def docker_free_gb(docker, image: str) -> float | None:
    """Free space on the Docker data disk (a full disk shows up as apt 'invalid signature' and odd layer failures)."""
    done = docker("run", "--rm", "--entrypoint", "df", image, "-Pk", "/", check=False, timeout=60)
    try:
        return int(done.stdout.decode().splitlines()[-1].split()[3]) / 1024 / 1024
    except (IndexError, ValueError, AttributeError):
        return None


def require_space(docker, image: str, need_gb: float) -> None:
    free = docker_free_gb(docker, image)
    if free is not None and free < need_gb:
        raise RuntimeError(f"the Docker disk has {free:.1f} GB free, this step needs about {need_gb:.0f} GB: "
                           "free space (docker builder prune) or raise Docker's disk size")


def container_dns_ok(docker, image: str, host: str = "pypi.org") -> bool:
    """Whether containers on this daemon can resolve names (a daemon ``dns`` setting can make them unable to)."""
    done = docker("run", "--rm", "--entrypoint", "getent", image, "hosts", host, check=False, timeout=60)
    return done.returncode == 0


DNS_HELP = ("containers on this Docker daemon cannot resolve host names (check the \"dns\" entry of the daemon "
            "config, e.g. ~/.docker/daemon.json). Either set DNS servers reachable from here, or set "
            "DYNBENCH_BUILD_PROXY so builds resolve names through the proxy.")


UBUNTU_HOSTS = ("ports.ubuntu.com", "archive.ubuntu.com", "security.ubuntu.com")


def apt_direct_step() -> str:
    """apt ignores no_proxy: when Ubuntu hosts are in DYNBENCH_BUILD_NO_PROXY, tell apt itself to go direct."""
    bypass = {h for h in os.environ.get("DYNBENCH_BUILD_NO_PROXY", "").split(",") if h}
    if not os.environ.get("DYNBENCH_BUILD_PROXY") or not (bypass & set(UBUNTU_HOSTS)):
        return ""
    return "RUN printf 'Acquire::http::Proxy \"false\";\\nAcquire::https::Proxy \"false\";\\n' > /etc/apt/apt.conf.d/99dynbench-direct\n"


def pip_env_step() -> str:
    """Retry flaky downloads in every pip step; ``DYNBENCH_PIP_INDEX`` selects a PyPI mirror (same pinned files)."""
    index = os.environ.get("DYNBENCH_PIP_INDEX")
    return "ENV PIP_RETRIES=10 PIP_DEFAULT_TIMEOUT=120" + (f" PIP_INDEX_URL={index}" if index else "") + "\n"


def apt_mirror_step() -> str:
    """``DYNBENCH_APT_MIRROR`` (e.g. https://mirrors.aliyun.com): fetch Ubuntu packages from a mirror.

    The official recipe does not pin apt package versions, so the source does not change what is promised;
    the mirror used is recorded in the build record.
    """
    mirror = os.environ.get("DYNBENCH_APT_MIRROR", "").rstrip("/")
    if not mirror:
        return ""
    return (f"RUN sed -i -e 's#http://ports.ubuntu.com/ubuntu-ports#{mirror}/ubuntu-ports#g' "
            f"-e 's#http://archive.ubuntu.com/ubuntu#{mirror}/ubuntu#g' -e 's#http://security.ubuntu.com/ubuntu#{mirror}/ubuntu#g' "
            "/etc/apt/sources.list\n")


MANIFEST_SCRIPT = ACTIVATE + (
    "echo OS=$(. /etc/os-release; echo $VERSION_ID); "
    "echo PY=$(python -c 'import sys;print(\".\".join(map(str,sys.version_info[:3])))'); "
    "echo TREE=$(git -C /testbed rev-parse HEAD^{tree}); "
    # Content tree: paths and blob ids only, so a mode-only difference (chmod -R 777 recorded in one build
    # and not the other) is reported separately instead of hiding behind one hash.
    "echo CONTENT=$(git -C /testbed ls-tree -r HEAD | awk '{print $3, $4}' | sha256sum | cut -c1-64); "
    "echo MODES=$(git -C /testbed ls-tree -r HEAD | awk '{print $1, $4}' | sha256sum | cut -c1-64); "
    "echo ARCH=$(uname -m); "
    "echo ---PIP; python -m pip freeze --exclude-editable 2>/dev/null | sort; "
    "echo ---CONDA; conda list --export 2>/dev/null | grep -v '^#' | sort")


def manifest(docker, image: str, platform: str | None = None) -> dict:
    plat = ["--platform", platform] if platform else []
    done = docker("run", "--rm", *plat, "--network", "none", "--entrypoint", "bash", image, "-c", MANIFEST_SCRIPT,
                  timeout=900, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"reading the manifest of {image} failed: {(done.stderr or b'').decode('utf-8', 'replace')[-600:]}")
    text = done.stdout.decode("utf-8", "replace")
    head, _, rest = text.partition("---PIP\n")
    pip, _, conda = rest.partition("---CONDA\n")
    fields = dict(line.split("=", 1) for line in head.splitlines() if "=" in line)
    return {"os": fields.get("OS"), "python": fields.get("PY"), "tree": fields.get("TREE"), "arch": fields.get("ARCH"),
            "content": fields.get("CONTENT"), "modes": fields.get("MODES"),
            "pip": sorted(l for l in pip.splitlines() if l.strip()),
            "conda": sorted(l for l in conda.splitlines() if l.strip())}


def _pip_map(lines):
    out = {}
    for line in lines:
        name, sep, version = line.partition("==")
        if sep:
            out[name.lower().replace("_", "-")] = version
    return out


def compare(official: dict, native: dict) -> dict:
    """Differences that matter for test behaviour; conda build strings differ by arch and are only listed."""
    a, b = _pip_map(official["pip"]), _pip_map(native["pip"])
    pip_diff = {k: [a.get(k), b.get(k)] for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)}
    def conda_names(lines):
        return {l.split("=")[0]: l.split("=")[1] if l.count("=") >= 1 else "" for l in lines}
    ca, cb = conda_names(official["conda"]), conda_names(native["conda"])
    conda_diff = {k: [ca.get(k), cb.get(k)] for k in sorted(set(ca) | set(cb)) if ca.get(k) != cb.get(k)}
    same_content = (official.get("content") == native.get("content")) if official.get("content") else \
        official["tree"] == native["tree"]
    checks = {"os": official["os"] == native["os"], "python": official["python"] == native["python"],
              "repo_content": same_content, "pip": not pip_diff}
    notes = []
    if same_content and official["tree"] != native["tree"]:
        notes.append("repository file modes differ (content identical)")
    return {"checks": checks, "aligned": all(checks.values()), "pip_diff": pip_diff, "conda_version_diff": conda_diff,
            "notes": notes}


def _build(docker, context: Path, tag: str, timeout: int = 7200) -> str:
    done = docker("build", "-q", *build_proxy_args(), "-t", tag, str(context), timeout=timeout, check=False)
    if done.returncode != 0:
        # Without docker's stderr a failed layer says nothing about why (network, arch, recipe).
        raise RuntimeError(f"building {tag} failed:\n{(done.stderr or b'').decode('utf-8', 'replace')[-3000:]}")
    return docker("image", "inspect", "--format", "{{.Id}}", tag).stdout.decode().strip()


def _exists(docker, tag: str) -> bool:
    return docker("image", "inspect", tag, check=False).returncode == 0


def build(docker, instance: dict, official: dict, arch: str, base_image: str) -> dict:
    """Build base, env, align and instance layers for ``arch``; returns tags, ids and timings."""
    spec = test_spec(instance, arch)
    env_key = spec.env_image_key.split(":")[0].rsplit(".", 1)[-1]
    py = official["python"]
    pip_pin = digest(official["pip"])[:12]
    tags = {"base": f"dynbench-swe/base:{arch}-{digest(base_image)[:12]}",
            "env": f"dynbench-swe/env:{arch}-{env_key}-py{py}",
            "align": f"dynbench-swe/align:{arch}-{env_key}-py{py}-{pip_pin}",
            "instance": f"dynbench-swe/eval:{arch}-{instance['instance_id'].lower()}-{pip_pin}"}
    timings, platform = {}, spec.platform
    with tempfile.TemporaryDirectory(prefix="swe-native-") as tmp:
        root = Path(tmp)
        steps = []
        base_df = re.sub(r"^FROM .*ubuntu:22\.04.*$", lambda m: f"FROM --platform={platform} {base_image}\n" + apt_mirror_step() + apt_direct_step(),
                         spec.base_dockerfile, count=1, flags=re.M)
        steps.append(("base", base_df, {}))
        env_script = re.sub(r"(conda create -n testbed python=)\S+", rf"\g<1>{py}", spec.setup_env_script)
        def with_pip(dockerfile: str) -> str:
            return re.sub(r"^(FROM .*)$", lambda m: m.group(1) + "\n" + pip_env_step(), dockerfile, count=1, flags=re.M)
        steps.append(("env", with_pip(spec.env_dockerfile.replace(spec.base_image_key, tags["base"])),
                      {"setup_env.sh": env_script}))
        align_df = (f"FROM --platform={platform} {tags['env']}\n" + pip_env_step() + "COPY official-freeze.txt /root/\n"
                    "RUN /bin/bash -c 'source /opt/miniconda3/bin/activate && conda activate testbed && "
                    "python -m pip install --no-deps -r /root/official-freeze.txt'\n")
        steps.append(("align", align_df, {"official-freeze.txt": "\n".join(official["pip"]) + "\n"}))
        steps.append(("instance", with_pip(spec.instance_dockerfile.replace(spec.env_image_key, tags["align"])),
                      {"setup_repo.sh": spec.install_repo_script}))
        for name, dockerfile, files in steps:
            if _exists(docker, tags[name]):
                timings[name] = "cached"
                continue
            context = root / name
            context.mkdir()
            (context / "Dockerfile").write_text(dockerfile, encoding="utf-8")
            for fname, content in files.items():
                (context / fname).write_text(content, encoding="utf-8")
            started = time.time()
            _build(docker, context, tags[name])
            timings[name] = round(time.time() - started, 1)
    image_id = docker("image", "inspect", "--format", "{{.Id}}", tags["instance"]).stdout.decode().strip()
    return {"tags": tags, "image_id": image_id, "arch": arch, "platform": platform, "build_seconds": timings,
            "recipe": f"swebench=={SWEBENCH_VERSION} make_test_spec(arch={arch!r})", "base_image": base_image,
            "apt_mirror": os.environ.get("DYNBENCH_APT_MIRROR") or None,
            "pip_index": os.environ.get("DYNBENCH_PIP_INDEX") or None}


def load_registry(state_dir: Path) -> dict:
    path = Path(state_dir) / REGISTRY
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_entry(state_dir: Path, task_id: str, entry: dict) -> None:
    path = Path(state_dir) / REGISTRY
    path.parent.mkdir(parents=True, exist_ok=True)
    data = load_registry(state_dir)
    data[task_id] = entry
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_docker(*args, timeout: float = 600, check: bool = True):
    return subprocess.run(["docker", *args], check=check, capture_output=True, timeout=timeout)
