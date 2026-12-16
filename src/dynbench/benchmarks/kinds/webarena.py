"""``webarena``: WebArena-Pro multi-container live web benchmark tasks.

Runs official Tier-0 deterministic WebArena-Pro tasks (``McGill-NLP/webarena-pro``, MIT)
against digest-pinned ``webarenapro/<site>@sha256:...`` containers on a fresh per-episode
``--internal`` Docker network (zero internet egress).

Zero-leak & anti-cheat isolation contract:
* Each episode creates an isolated ``--internal`` Docker bridge network and generates a
  fresh per-episode ``WP_EVAL_TOKEN`` secret.
* Only the 1..N ``webarenapro/<site>@sha256:...`` service containers needed by the task
  and the fresh ``--read-only`` grader container receive ``WP_EVAL_TOKEN``. The agent
  container NEVER receives ``WP_EVAL_TOKEN``, hidden ``reference.eval`` specs, or
  ``oracle_commands``.
* After the agent loop finishes, ``/workspace/answer.txt`` is safely read (symlink
  rejected, bounded to 64 KiB UTF-8) and the agent container is stopped and removed
  BEFORE grading starts.
* A fresh ``--read-only`` grader container attached to the same ``--internal`` network
  executes official upstream ``webarena_pro_core.eval`` strictly restricted to Tier-0
  deterministic strategies (``backend_state`` + ``answer_match``), returning structured
  JSON on stdout.
* Every container and the ``--internal`` network are unconditionally torn down in
  ``finally:``.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterable

from ...execution.locality import canonical_locality_key
from ..base import register, run_id, sha
from ..images import ensure_built
from .terminal import TerminalTask

logger = logging.getLogger(__name__)

DIGEST_RE = re.compile(r".+@sha256:[0-9a-f]{64}")
SITE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
MAX_ANSWER_BYTES = 65_536

WEBARENA_SYSTEM_PROMPT = """You are operating a Linux terminal inside an isolated container to complete a web task.
Live WebArena-Pro web application(s) are running on the internal Docker network (there is no Internet access).
Each turn, reply with exactly one fenced ```bash code block containing the next command(s) to run.
You can interact with the live web application(s) using `curl`, `python3` (`requests`, `httpx`, `beautifulsoup4`), and `jq`.
Commands run non-interactively with bash in `/workspace` and a {timeout}s time limit; do not start editors or pagers.
If the task asks for a text/numeric answer, write ONLY your final answer to `/workspace/answer.txt`.
When you have completed all required actions on the web application(s) and written `/workspace/answer.txt` (if applicable), reply with the single word DONE and no code block.
You have at most {steps} turns."""

_EXTRACT_ANSWER_PY = (
    "import os, stat, sys\n"
    "if os.path.realpath('/workspace') != '/workspace':\n"
    "    sys.exit(0)\n"
    "p = '/workspace/answer.txt'\n"
    "flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)\n"
    "try:\n"
    "    fd = os.open(p, flags)\n"
    "except OSError:\n"
    "    sys.exit(0)\n"
    "try:\n"
    "    if not stat.S_ISREG(os.fstat(fd).st_mode):\n"
    "        sys.exit(0)\n"
    "    chunks = []\n"
    f"    rem = {MAX_ANSWER_BYTES}\n"
    "    while rem > 0:\n"
    "        chunk = os.read(fd, min(16384, rem))\n"
    "        if not chunk:\n"
    "            break\n"
    "        chunks.append(chunk)\n"
    "        rem -= len(chunk)\n"
    "    sys.stdout.buffer.write(b''.join(chunks))\n"
    "finally:\n"
    "    os.close(fd)\n"
)


def site_env_key(site: str) -> str:
    return site.upper().replace("-", "_")


def canonical_sites(raw_sites: Any) -> tuple[str, ...]:
    """Return a canonical sorted, deduplicated tuple of WebArena site names."""
    if raw_sites is None:
        return ()
    if isinstance(raw_sites, str):
        s = raw_sites.strip()
        return (s,) if s else ()
    if isinstance(raw_sites, Iterable):
        return tuple(sorted({str(s).strip() for s in raw_sites if s is not None and str(s).strip()}))
    return ()


def _ordered_unique_sites(raw_sites: Any) -> list[str]:
    """Preserve primary-site order (``sites[0]`` for upstream grader) while deduplicating."""
    if raw_sites is None:
        return []
    if isinstance(raw_sites, str):
        s = raw_sites.strip()
        return [s] if s else []
    if isinstance(raw_sites, Iterable):
        return list(dict.fromkeys(str(s).strip() for s in raw_sites if s is not None and str(s).strip()))
    return []


def site_container_env(site: str, port: int, eval_token: str) -> dict[str, str]:
    """Build upstream-aligned container environment variables for a WebArena-Pro site."""
    public_url = f"http://{site}:{port}" if port != 80 else f"http://{site}"
    env: dict[str, str] = {"WP_EVAL_TOKEN": eval_token}
    if site == "flight-search":
        env["REQUIRE_PASSKEY"] = "false"
        env["BENCHMARK_PASSCODE"] = "1"
    elif site == "nextcloud":
        env["WP_NEXTCLOUD_URL"] = public_url
        env["WP_NEXTCLOUD_HOST_PORT"] = str(port)
        env["NEXTCLOUD_TRUSTED_DOMAINS"] = f"localhost * 127.0.0.1 {site} {site}:{port}"
    elif site == "mattermost":
        ws_url = public_url.replace("http://", "ws://", 1)
        env["MM_PLUGINSETTINGS_ENABLE"] = "true"
        env["MM_SERVICESETTINGS_SITEURL"] = public_url
        env["MM_SERVICESETTINGS_WEBSOCKETURL"] = ws_url
    elif site == "firefly":
        env["APP_URL"] = public_url
        env["ASSET_URL"] = public_url
    elif site == "metabase":
        env["MB_SITE_URL"] = public_url
    elif site == "pipedrive":
        env["NEXTAUTH_URL"] = public_url
    elif site == "penpot":
        env["PENPOT_PUBLIC_URI"] = f"{public_url}/"
        env["PENPOT_FLAGS"] = (
            "enable-login-with-password disable-email-verification "
            "disable-smtp disable-secure-session-cookies"
        )
    return env


def parse_grader_stdout(stdout: str, exit_code: int | None) -> dict[str, Any]:
    """Strictly parse structured JSON from the fresh read-only WebArena grader container."""
    if exit_code is None:
        return {
            "grader_status": "grader_timeout",
            "grader_executed_in_docker": False,
            "grader_exit_code": None,
            "passed": None,
            "score": None,
        }
    if exit_code != 0:
        return {
            "grader_status": "grader_error",
            "grader_executed_in_docker": True,
            "grader_exit_code": exit_code,
            "passed": None,
            "score": None,
        }
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return {
            "grader_status": "grader_error",
            "grader_executed_in_docker": True,
            "grader_exit_code": exit_code,
            "passed": None,
            "score": None,
        }
    try:
        data = json.loads(lines[-1])
    except ValueError:
        return {
            "grader_status": "grader_error",
            "grader_executed_in_docker": True,
            "grader_exit_code": exit_code,
            "passed": None,
            "score": None,
        }
    if not isinstance(data, dict) or not isinstance(data.get("passed"), bool):
        return {
            "grader_status": "grader_error",
            "grader_executed_in_docker": True,
            "grader_exit_code": exit_code,
            "passed": None,
            "score": None,
        }
    if data.get("inconclusive"):
        return {
            "grader_status": "grader_inconclusive",
            "grader_executed_in_docker": True,
            "grader_exit_code": exit_code,
            "passed": None,
            "score": None,
            "grader_detail": data.get("nodes") or {},
        }
    score = data.get("score")
    return {
        "grader_status": "completed",
        "grader_executed_in_docker": True,
        "grader_exit_code": exit_code,
        "passed": bool(data["passed"]),
        "score": float(score) if isinstance(score, (int, float)) else float(bool(data["passed"])),
        "grader_detail": data.get("nodes") or {},
    }


@register
class WebArenaTask(TerminalTask):
    name = "webarena"
    grader_id = "docker/webarena-pro-tier0/v1"
    environment = "docker-task"
    interactive = True
    harness = "terminal-loop"
    needs_actions = ("shell",)
    max_steps = 20
    command_timeout = 90
    limits = {"cpus": 2, "memory": "2g", "pids": 256}

    def question(self, payload: dict) -> str:
        return str(payload.get("question") or payload["instruction"])

    def locality_key(self, record) -> str:
        """Canonical sorted site-set locality key matching ``execution.locality.default_locality_key``."""
        payload = getattr(getattr(record, "task", None), "payload", None) or {}
        raw = payload.get("sites") or payload.get("webarena_sites") or payload.get("site_names") or payload.get("site")
        sites = canonical_sites(raw)
        if sites:
            return canonical_locality_key(sites)
        bid = getattr(getattr(record, "task", None), "benchmark_id", None)
        return f"bench:{bid}" if isinstance(bid, str) and bid.strip() else "__default__"

    def load(self, root: Path, entry: dict, limit: int, *, state_dir: Path | None = None,
             auto_pull: bool = False):
        records = super().load(root, entry, limit, state_dir=state_dir, auto_pull=auto_pull)
        site_catalog = (entry.get("webarena") or {}).get("sites") or {}
        for rec in records:
            payload = rec.task.payload
            raw_sites = payload.get("sites") or payload.get("webarena_sites") or payload.get("site_names") or payload.get("site")
            ordered = _ordered_unique_sites(raw_sites)
            if ordered:
                # Keep primary-site order in payload["sites"] (upstream grader reads sites[0])
                # while exposing canonical sorted site tuple + site_images for locality & prefetch.
                payload["sites"] = ordered
                sorted_sites = list(canonical_sites(ordered))
                payload["webarena_sites"] = sorted_sites
                if site_catalog and "site_images" not in payload:
                    images = {
                        s: site_catalog[s]["image"]
                        for s in sorted_sites
                        if isinstance(site_catalog.get(s), dict) and site_catalog[s].get("image")
                    }
                    if images:
                        payload["site_images"] = images
        return records

    def check_entry(self, root: Path, entry: dict) -> None:
        if not entry.get("tasks"):
            raise ValueError(f"{entry['benchmark_id']}: tasks file required")
        spec = entry.get("webarena") or {}
        sites = spec.get("sites")
        if not isinstance(sites, dict) or not sites:
            raise ValueError(f"{entry['benchmark_id']}: webarena.sites map required")
        for sname, sinfo in sites.items():
            if not SITE_NAME_RE.fullmatch(str(sname)):
                raise ValueError(f"{entry['benchmark_id']}: invalid site name {sname!r}")
            img = str((sinfo or {}).get("image") or "")
            port = (sinfo or {}).get("port")
            if not DIGEST_RE.fullmatch(img):
                raise ValueError(f"{entry['benchmark_id']}: site {sname!r} image must be digest-pinned (@sha256:...)")
            if not isinstance(port, int) or not (1 <= port <= 65535):
                raise ValueError(f"{entry['benchmark_id']}: site {sname!r} needs integer port 1..65535")
        for key in ("agent_image", "grader_image"):
            img_spec = spec.get(key)
            if not isinstance(img_spec, dict) or not img_spec.get("build"):
                raise ValueError(f"{entry['benchmark_id']}: webarena.{key}.build required")
            bdir = (root / str(img_spec["build"])).resolve()
            if not bdir.is_dir():
                raise ValueError(f"{entry['benchmark_id']}: webarena.{key}.build directory missing: {bdir}")

    def leaks(self, record, prompt: str) -> bool:
        ref = record.reference or {}
        for cmd in ref.get("oracle_commands") or []:
            c = str(cmd).strip()
            if len(c) >= 20 and c in prompt:
                return True
        ev = ref.get("eval") or {}
        for node in ev.get("nodes") or []:
            for strat in (node.get("eval_config") or {}).get("strategies") or []:
                cfg = strat.get("config") or {}
                for pat_list_key in ("must_include", "exact_match"):
                    vals = cfg.get(pat_list_key)
                    if isinstance(vals, str):
                        vals = [vals]
                    for v in vals or []:
                        vs = str(v).strip()
                        if len(vs) >= 8 and vs in prompt:
                            return True
        return False

    def _build_local_image(self, ctx, entry: dict, key: str) -> str:
        spec = entry["webarena"][key]
        build_dir = ctx.root / spec["build"]
        df = spec.get("dockerfile", "Dockerfile")
        name = f"built-{spec['build'].replace('/', '-')}-{df.lower()}"
        ref = ctx.cached(
            f"wap-img:{entry['benchmark_id']}:{key}",
            lambda: ensure_built(ctx.root, ctx.state_dir, name, build_dir, dockerfile=df),
        )
        return ctx.runner.resolved_ref(ref) if hasattr(ctx, "runner") and ctx.runner is not None else f"dynbench/{name}:lock"

    def _ensure_site_image(self, ctx, image_ref: str) -> str:
        def _pull() -> str:
            docker = self._docker(ctx)
            chk = docker("image", "inspect", "--format={{.Id}}", image_ref, check=False, timeout=30)
            if chk.returncode != 0:
                docker("pull", image_ref, timeout=900)
                chk = docker("image", "inspect", "--format={{.Id}}", image_ref, timeout=30)
            return chk.stdout.decode().strip()
        return ctx.cached(f"wap-site-img:{image_ref}", _pull)

    def prepare(self, ctx, entry, records) -> dict:
        agent_ref = self._build_local_image(ctx, entry, "agent_image")
        grader_ref = self._build_local_image(ctx, entry, "grader_image")
        site_catalog = entry["webarena"]["sites"]
        needed_sites: set[str] = set()
        for r in records:
            for s in r.task.payload.get("sites") or []:
                needed_sites.add(str(s))
        pulled: dict[str, str] = {}
        failed: dict[str, str] = {}
        for s in sorted(needed_sites):
            img_ref = site_catalog[s]["image"]
            try:
                pulled[s] = self._ensure_site_image(ctx, img_ref)
            except Exception as err:
                failed[s] = str(err)[:400]
        return {
            "benchmark_id": entry["benchmark_id"],
            "prepared": not failed,
            "agent_image": agent_ref,
            "grader_image": grader_ref,
            "sites": pulled,
            "failed": failed,
        }

    def _wait_site_ready(self, ctx, agent_name: str, site: str, port: int, timeout_s: int = 90) -> None:
        probe = (
            "import time, urllib.request, urllib.error, sys\n"
            f"url = 'http://{site}:{port}/'\n"
            f"deadline = time.time() + {timeout_s}\n"
            "last = ''\n"
            "while time.time() < deadline:\n"
            "  try:\n"
            "    with urllib.request.urlopen(url, timeout=3) as r:\n"
            "      sys.exit(0)\n"
            "  except urllib.error.HTTPError:\n"
            "    sys.exit(0)\n"
            "  except Exception as e:\n"
            "    last = str(e)\n"
            "    time.sleep(0.5)\n"
            "sys.stderr.write(f'not ready: {url}: {last}\\n')\n"
            "sys.exit(1)\n"
        )
        done = self._docker(ctx)("exec", agent_name, "python3", "-c", probe, timeout=timeout_s + 15, check=False)
        if done.returncode != 0:
            err = (done.stderr or b"").decode("utf-8", "replace").strip()
            raise RuntimeError(f"WebArena site {site}:{port} failed health probe: {err[:300]}")

    def _start_site_container(
        self,
        ctx,
        site: str,
        sinfo: dict[str, Any],
        svc_name: str,
        network_name: str,
        eval_token: str,
    ) -> str:
        docker = self._docker(ctx)
        self._ensure_site_image(ctx, sinfo["image"])
        env_args: list[str] = []
        for k, v in sorted(site_container_env(site, int(sinfo["port"]), eval_token).items()):
            env_args += ["-e", f"{k}={v}"]
        docker(
            "run", "-d", "--name", svc_name,
            "--label", f"dynbench={self.name}",
            "--network", network_name,
            "--network-alias", site,
            "--memory", str(sinfo.get("memory", "2g")),
            "--cpus", str(sinfo.get("cpus", 2)),
            *env_args,
            sinfo["image"],
            timeout=120,
        )
        return svc_name

    def _start_sites(
        self,
        ctx,
        site_catalog: dict[str, Any],
        task_sites: list[str],
        network_name: str,
        suffix: str,
        eval_token: str,
    ) -> list[str]:
        """Launch all required site containers for an episode (in parallel when >1 site)."""
        specs = [(site, f"dynbench-wap-svc-{site}-{suffix}", site_catalog[site]) for site in task_sites]
        if len(specs) == 1:
            site, svc_name, sinfo = specs[0]
            return [self._start_site_container(ctx, site, sinfo, svc_name, network_name, eval_token)]

        first_error: BaseException | None = None
        launched: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=min(len(specs), 8), thread_name_prefix="dynbench-wap-start") as pool:
            futures = {
                pool.submit(self._start_site_container, ctx, site, sinfo, svc_name, network_name, eval_token): site
                for site, svc_name, sinfo in specs
            }
            # Wait for ALL launch threads to settle before raising so teardown never races a sibling docker run.
            for fut in as_completed(futures):
                site = futures[fut]
                try:
                    launched[site] = fut.result()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
        if first_error is not None:
            raise first_error
        return [launched[site] for site, _, _ in specs]

    def _wait_sites_ready(
        self,
        ctx,
        agent_name: str,
        site_catalog: dict[str, Any],
        task_sites: list[str],
    ) -> None:
        """Poll HTTP health across all required sites in parallel so startup takes max(site_boot)."""
        if len(task_sites) == 1:
            site = task_sites[0]
            sinfo = site_catalog[site]
            self._wait_site_ready(ctx, agent_name, site, int(sinfo["port"]), timeout_s=int(sinfo.get("boot_timeout", 90)))
            return

        first_error: BaseException | None = None
        pool = ThreadPoolExecutor(max_workers=min(len(task_sites), 8), thread_name_prefix="dynbench-wap-probe")
        try:
            futures = {
                pool.submit(
                    self._wait_site_ready,
                    ctx,
                    agent_name,
                    site,
                    int(site_catalog[site]["port"]),
                    int(site_catalog[site].get("boot_timeout", 90)),
                ): site
                for site in task_sites
            }
            for fut in as_completed(futures):
                try:
                    fut.result()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
                        # Remove agent container immediately so any sibling `docker exec` health probe
                        # exits promptly instead of waiting out its full boot_timeout.
                        try:
                            self._docker(ctx)("rm", "-f", "-v", agent_name, timeout=30, check=False)
                        except Exception as rm_exc:
                            logger.debug("ignoring best-effort agent container removal %s: %s", agent_name, rm_exc)
        finally:
            pool.shutdown(wait=True)
        if first_error is not None:
            raise first_error

    def _start_stack(self, ctx, entry: dict, record, run_tag: str) -> dict[str, Any]:
        docker = self._docker(ctx)
        site_catalog = entry["webarena"]["sites"]
        task_sites = _ordered_unique_sites(record.task.payload.get("sites"))
        if not task_sites:
            raise ValueError(f"{record.task.task_id}: task has no sites")
        eval_token = secrets.token_hex(24)
        suffix = sha(run_id(ctx.stamp, run_tag, record.task.task_id, uuid.uuid4().hex[:8]))[:14]
        network_name = f"dynbench-wap-net-{suffix}"
        agent_name = f"dynbench-wap-agent-{suffix}"
        planned_service_names = [f"dynbench-wap-svc-{site}-{suffix}" for site in task_sites]

        agent_ref = self._build_local_image(ctx, entry, "agent_image")
        grader_ref = self._build_local_image(ctx, entry, "grader_image")

        docker("network", "create", "--internal", network_name, timeout=30)
        try:
            service_names = self._start_sites(ctx, site_catalog, task_sites, network_name, suffix, eval_token)

            docker(
                "run", "-d", "--name", agent_name,
                "--label", f"dynbench={self.name}",
                "--init",
                "--network", network_name,
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--cpus", str(self.limits["cpus"]),
                "--memory", str(self.limits["memory"]),
                "--pids-limit", str(self.limits["pids"]),
                "-w", "/workspace",
                agent_ref,
                "sleep", "infinity",
                timeout=120,
            )

            self._wait_sites_ready(ctx, agent_name, site_catalog, task_sites)
        except Exception:
            self._teardown_stack(ctx, [agent_name, *planned_service_names], network_name)
            raise

        return {
            "network": network_name,
            "agent_name": agent_name,
            "service_names": service_names,
            "eval_token": eval_token,
            "agent_image": agent_ref,
            "grader_image": grader_ref,
            "sites": task_sites,
        }

    def _teardown_stack(self, ctx, names: list[str], network_name: str) -> None:
        docker = self._docker(ctx)
        unique_names = list(dict.fromkeys(n for n in names if n))
        if len(unique_names) <= 1:
            for cname in unique_names:
                docker("rm", "-f", "-v", cname, timeout=60, check=False)
        else:
            with ThreadPoolExecutor(max_workers=min(len(unique_names), 8), thread_name_prefix="dynbench-wap-rm") as pool:
                futs = [pool.submit(docker, "rm", "-f", "-v", cname, timeout=60, check=False) for cname in unique_names]
                for fut in futs:
                    try:
                        fut.result()
                    except Exception as rm_exc:
                        logger.debug("ignoring best-effort stack container removal on %s: %s", network_name, rm_exc)
        docker("network", "rm", network_name, timeout=30, check=False)

    def _extract_answer(self, ctx, agent_name: str) -> str:
        try:
            done = self._docker(ctx)(
                "exec", agent_name, "python3", "-s", "-c", _EXTRACT_ANSWER_PY,
                timeout=15, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if done.returncode != 0:
            return ""
        return (done.stdout or b"").decode("utf-8", "replace").strip()

    def _grade_stack(self, ctx, entry: dict, record, stack: dict[str, Any], answer_text: str) -> dict[str, Any]:
        docker = self._docker(ctx)
        site_catalog = entry["webarena"]["sites"]
        env_args: list[str] = ["-e", f"WP_EVAL_TOKEN={stack['eval_token']}"]
        for sname, sinfo in sorted(site_catalog.items()):
            port = int(sinfo["port"])
            url = f"http://{sname}:{port}" if port != 80 else f"http://{sname}"
            env_args += ["-e", f"WP_{site_env_key(sname)}_URL={url}"]

        payload = json.dumps(
            {
                "eval": record.reference["eval"],
                "answer": answer_text,
                "sites": stack["sites"],
            },
            ensure_ascii=False,
        ).encode("utf-8")

        grader_name = f"dynbench-wap-grader-{uuid.uuid4().hex[:10]}"
        started = time.time()
        try:
            done = docker(
                "run", "--rm", "-i",
                "--name", grader_name,
                "--label", f"dynbench={self.name}",
                "--network", stack["network"],
                "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--cpus", "1",
                "--memory", "1g",
                "--pids-limit", "128",
                *env_args,
                stack["grader_image"],
                "python3", "-s", "/opt/grade_webarena.py",
                timeout=120,
                check=False,
                input_bytes=payload,
            )
            stdout = (done.stdout or b"").decode("utf-8", "replace")
            code: int | None = done.returncode
        except subprocess.TimeoutExpired:
            docker("rm", "-f", grader_name, timeout=30, check=False)
            stdout, code = "", None

        parsed = parse_grader_stdout(stdout, code)
        parsed["grader_seconds"] = round(time.time() - started, 2)
        parsed["grader_output_sha256"] = sha(stdout)
        parsed["grader_network"] = "internal"
        return parsed

    def run_task(self, ctx, entry, record, model) -> dict:
        steps = int(ctx.options.get("max_steps") or self.max_steps)
        spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
        system = WEBARENA_SYSTEM_PROMPT.format(timeout=self.command_timeout, steps=steps)
        instruction = self.question(record.task.payload)
        row = self.base_row(ctx, entry, record, model, spec, system + "\n" + instruction)
        row.update(max_steps=steps, agent_protocol="bash-block-per-turn/v1")
        messages = [{"role": "system", "content": system}, {"role": "user", "content": instruction}]

        started = time.time()
        stack = self._start_stack(ctx, entry, record, model.endpoint.config_id)
        try:
            row["environment"] = {
                "sites": stack["sites"],
                "agent_image": stack["agent_image"],
                "grader_image": stack["grader_image"],
                "network": "internal",
                "limits": self.limits,
            }
            episode = self.episode(ctx, model, spec, messages, stack["agent_name"], steps)
            fields = self.episode_fields(episode)
            if fields["status"] == "model_error":
                answer_text = ""
                grading = {
                    "grader_status": "abstained",
                    "grader_executed_in_docker": False,
                    "grader_exit_code": None,
                    "grader_seconds": 0.0,
                    "grader_network": "none",
                    "passed": None,
                }
            else:
                answer_text = self._extract_answer(ctx, stack["agent_name"])
                # Stop and remove the agent container BEFORE running the fresh read-only grader.
                self._stop(ctx, stack["agent_name"])
                grading = self._grade_stack(ctx, entry, record, stack, answer_text)
        finally:
            self._teardown_stack(ctx, [stack["agent_name"], *stack["service_names"]], stack["network"])

        passed = (
            grading["passed"]
            if grading.get("grader_executed_in_docker") and fields["status"] != "model_error"
            else None
        )
        if passed is None and grading.get("passed") is not None:
            grading = {**grading, "passed": None}
        if ctx.options.get("keep_answers"):
            row["answer_extracted"] = answer_text
        row.update(
            fields,
            latency_s=round(time.time() - started, 2),
            grading=grading,
            passed=passed,
        )
        return row

    def controls(self, ctx, entry, records) -> list[dict]:
        rows: list[dict] = []
        control_records = [r for r in records if (r.reference or {}).get("oracle_commands")]
        if not control_records:
            raise ValueError(f"{entry['benchmark_id']}: no tasks with reference.oracle_commands available for controls")

        for record in control_records:
            ref = record.reference or {}
            cases: list[tuple[str, list[str], bool]] = [
                ("no_op", [], False),
                ("wrong_answer", ["printf 'WRONG_UNRELATED_VALUE_00000\\n' > /workspace/answer.txt"], False),
                ("oracle", list(ref["oracle_commands"]), True),
            ]
            for extra in ref.get("controls") or []:
                cases.append((str(extra["name"]), list(extra["commands"]), bool(extra["expected"])))

            for ctrl_name, cmds, expected in cases:
                stack = self._start_stack(ctx, entry, record, f"ctrl-{ctrl_name}")
                try:
                    for cmd in cmds:
                        res = self._exec(ctx, stack["agent_name"], cmd, self.command_timeout)
                        if expected and res["exit_code"] != 0:
                            raise RuntimeError(
                                f"{record.task.task_id} control {ctrl_name!r} command failed "
                                f"(exit={res['exit_code']}): {res['output'][-400:]}"
                            )
                    answer_text = self._extract_answer(ctx, stack["agent_name"])
                    self._stop(ctx, stack["agent_name"])
                    grading = self._grade_stack(ctx, entry, record, stack, answer_text)
                finally:
                    self._teardown_stack(ctx, [stack["agent_name"], *stack["service_names"]], stack["network"])
                observed = grading["passed"]
                rows.append({
                    "control": ctrl_name,
                    "task_id": record.task.task_id,
                    "expected_pass": expected,
                    "observed_pass": observed,
                    "ok": observed is expected,
                })
        return rows
