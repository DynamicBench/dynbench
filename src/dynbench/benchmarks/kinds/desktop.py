"""Desktop GUI tasks (WAA, OSWorld, ported macOS) behind the common entry point.

The catalog entry points at ``configs/platforms/desktop.json`` and names an
adapter and an environment. Execution reuses ``dynbench.platforms``: one
fresh task overlay per episode on the read-only layer chain, screenshot-only
observation, official or ported verifier outside the agent loop. The episode
record (``dynbench-desktop-episode/v3``) is folded into the common row.

This kind needs a KVM host with the layer images built; ``requirements``
reports what is missing instead of failing late.
"""
from __future__ import annotations

import json
import os
import uuid
import weakref
from dataclasses import dataclass
from pathlib import Path

from ...platforms.paths import expand_path
from ..base import TaskKind, register, run_id, sha

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off", ""})


def _parse_bool_env(raw: str | None) -> bool | None:
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in _TRUTHY:
        return True
    if val in _FALSY:
        return False
    return None


def _parse_positive_int(raw, name: str) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}") from exc
    if val < 1:
        raise ValueError(f"{name} must be >= 1, got {val}")
    return val


@dataclass(frozen=True)
class _Task:
    task_id: str
    benchmark_id: str
    source_revision: str
    payload: dict


@dataclass(frozen=True)
class DesktopRecord:
    task: _Task
    reference: dict
    relative_path: str


@register
class DesktopTask(TaskKind):
    name = "desktop"
    grader_id = "desktop/benchmark-verifier/v1"
    environment = "desktop-vm"
    interactive = True
    harness = "desktop-loop"
    needs_model = ("text", "image")
    needs_actions = ("gui",)
    max_steps = 15

    def _config(self, root: Path, entry: dict) -> dict:
        return json.loads((root / entry["desktop_config"]).read_text(encoding="utf-8"))

    def check_entry(self, root, entry) -> None:
        for key in ("desktop_config", "adapter", "environment"):
            if not entry.get(key):
                raise ValueError(f"{entry.get('benchmark_id')}: {key} required for desktop tasks")
        config = self._config(root, entry)
        if entry["adapter"] not in config["adapters"] or entry["environment"] not in config["environments"]:
            raise ValueError(f"{entry['benchmark_id']}: adapter/environment not in {entry['desktop_config']}")
        adapter_os = config["adapters"][entry["adapter"]]["os"]
        if config["environments"][entry["environment"]]["os"] != adapter_os:
            raise ValueError(f"{entry['benchmark_id']}: adapter OS and environment OS differ")

    def tasks_digest(self, root, entry, *, state_dir=None) -> str | None:
        spec = self._config(root, entry)["adapters"][entry["adapter"]]
        return sha(json.dumps({"adapter": entry["adapter"], "tasks": spec["tasks"]}, sort_keys=True))

    def requirements(self, root, entry) -> dict:
        config = self._config(root, entry)
        env = config["environments"][entry["environment"]]
        runtime = config["runtimes"][env["runtime"]]
        try:
            task_root = root / expand_path(config["adapters"][entry["adapter"]]["task_root"])
        except ValueError:   # ${DYNBENCH_NATIVE} not set on this machine
            task_root = None
        return {"environment": self.environment, "os": env["os"], "runtime_image": runtime.get("image"),
                "kvm": os.path.exists("/dev/kvm"), "task_root_present": bool(task_root and task_root.exists()),
                "default_layer": env.get("default_layer"), "resources": env.get("resources")}

    def load(self, root, entry, limit, *, state_dir=None, auto_pull: bool = False) -> tuple:
        from ...core.data import ensure_tasks, resolve_tasks_path
        from ...platforms.adapters import adapter_from_config
        if entry.get("data_recipe") and entry.get("tasks"):
            sd = state_dir or (root / ".local")
            if auto_pull:
                ensure_tasks(root, sd, entry)
            else:
                tpath = resolve_tasks_path(root, entry, state_dir=sd)
                if not tpath.is_file():
                    raise FileNotFoundError(
                        f"{entry['benchmark_id']}: tasks file missing at {tpath} "
                        f"(run `dynbench data pull --select {entry['benchmark_id']}`)"
                    )
        config = self._config(root, entry)
        adapter = adapter_from_config(config, entry["adapter"], str(root))
        records = []
        for rel in config["adapters"][entry["adapter"]]["tasks"][:limit]:
            loaded = adapter.load(rel)
            records.append(DesktopRecord(_Task(loaded.task_id, entry["benchmark_id"], loaded.sha256,
                                               {"instruction": loaded.instruction}),
                                         {"verifier": "benchmark evaluator (kept in the task file, never sent)"}, rel))
        return tuple(records)

    def leaks(self, record, prompt: str) -> bool:
        return False

    @staticmethod
    def episode_id(ctx, entry, record, who: str) -> str:
        # The QMP socket lives under <run_root>/<run_id>/ctl/; AF_UNIX paths max out at 107 bytes, so keep this short.
        # Include a 6-hex random suffix so concurrent attempts/episodes (--grade-jobs 2) never collide on run_dir/name.
        return run_id(ctx.stamp, sha(entry["benchmark_id"] + "/" + record.relative_path)[:8],
                      who[:12], uuid.uuid4().hex[:6])

    @staticmethod
    def _warm_pool_config(ctx) -> tuple[bool, int, object | None]:
        """Resolve opt-in KVM warm pool settings from ``ctx.options`` and ``DYNBENCH_KVM_*`` env vars."""
        from ...platforms.environments import WarmVMPoolRegistry

        opt = ctx.options.get("kvm_warm_pool")
        external_registry: WarmVMPoolRegistry | None = opt if isinstance(opt, WarmVMPoolRegistry) else None
        requested_max: int | None = None

        if external_registry is not None:
            enabled = True
            requested_max = external_registry.max_warm
        elif isinstance(opt, dict):
            enabled = bool(opt.get("enabled", True))
            if opt.get("max_warm") is not None:
                requested_max = _parse_positive_int(opt["max_warm"], "kvm_warm_pool.max_warm")
        elif opt is not None:
            enabled = bool(opt)
        else:
            env_enabled = _parse_bool_env(os.environ.get("DYNBENCH_KVM_WARM_POOL"))
            enabled = bool(env_enabled)

        if ctx.options.get("kvm_max_warm") is not None:
            requested_max = _parse_positive_int(ctx.options["kvm_max_warm"], "kvm_max_warm")

        env_cap_raw = os.environ.get("DYNBENCH_KVM_MAX_WARM")
        env_cap = _parse_positive_int(env_cap_raw, "DYNBENCH_KVM_MAX_WARM") if (env_cap_raw and env_cap_raw.strip()) else None
        hard_cap = min(4, env_cap) if env_cap is not None else 4

        if requested_max is not None:
            max_warm = min(max(1, requested_max), hard_cap)
        elif env_cap is not None:
            max_warm = hard_cap
        else:
            max_warm = 1

        return enabled, max_warm, external_registry

    @staticmethod
    def _get_warm_pool_registry(ctx, max_warm: int, external_registry=None):
        from ...platforms.environments import WarmVMPoolRegistry

        if external_registry is not None:
            return external_registry

        def _create() -> WarmVMPoolRegistry:
            reg = WarmVMPoolRegistry(max_warm=max_warm)
            try:
                weakref.finalize(ctx, reg.close)
            except TypeError:
                pass
            return reg

        return ctx.cached("_desktop_warm_vm_pools", _create)

    @staticmethod
    def close_warm_pools(ctx, *, join_timeout: float = 30.0) -> dict:
        """Close and remove any run-scoped ``WarmVMPoolRegistry`` attached to ``ctx``."""
        cache = getattr(ctx, "_cache", None)
        guard = getattr(ctx, "_locks_guard", None)
        locks = getattr(ctx, "_locks", None)
        if not isinstance(cache, dict):
            return {}
        key = "_desktop_warm_vm_pools"
        if guard is not None and isinstance(locks, dict):
            with guard:
                key_lock = locks.get(key)
            if key_lock is not None:
                with key_lock:
                    reg = cache.pop(key, None)
            else:
                with guard:
                    reg = cache.pop(key, None)
        else:
            reg = cache.pop(key, None)
        if reg is None:
            return {}
        return reg.close(join_timeout=join_timeout)

    def _resolve_desktop_profile(self, ctx, env_spec: dict) -> tuple[dict, str | None]:
        """Resolve ``--env-profile`` for this desktop OS and map to an explicit backend override when requested."""
        from ...environments.profiles import resolve_profile
        os_name = env_spec.get("os", "")
        target = {
            "linux": "linux-desktop",
            "macos": "macos-desktop",
            "windows": "windows-desktop",
            "android": "android-desktop",
        }.get(os_name)
        requested = ctx.options.get("env_profile") or "auto"
        if not target:
            return {"selected": requested, "status": "official", "requested": requested}, None
        res = resolve_profile(ctx.state_dir, target, requested)
        backend_map = {
            "docker-container": "container",
            "tart-vm": "tart",
            "kvm-vm": "vm",
            "kvm-android": "vm",
            "redroid-container": "redroid",
        }
        desired = backend_map.get(res["profile"]["backend"])
        available = env_spec.get("backends") or ["vm"]
        # Honor explicit official/lite backend when configured; under auto fallback let choose_backend pick host-capable.
        override = desired if (requested in ("official", "lite") or res["status"] == "lite-aligned") and desired in available else None
        return res, override

    def _episode(self, ctx, entry, record, model=None, mode: str = "agent") -> dict:
        from ...platforms.adapters import adapter_from_config
        from ...platforms.agent import AdapterModelClient, ModelClient, run_episode
        from ...platforms.environments import (
            AndroidEnvironment,
            QemuDockerVM,
            WarmVMLease,
            environment_from_config,
            warm_vm_pool_key,
        )
        config = self._config(ctx.root, entry)
        adapter = adapter_from_config(config, entry["adapter"], str(ctx.root))
        task = adapter.load(record.relative_path)
        client = None
        if model is not None:
            if hasattr(model, "adapter") and hasattr(model.adapter, "chat"):
                client = AdapterModelClient(
                    model,
                    max_tokens=ctx.max_output_tokens,
                    reasoning_effort=self.effective_reasoning_effort(ctx, model),
                )
            else:
                endpoint = model.endpoint
                client = ModelClient(model=endpoint.model_name, base_url=endpoint.url, api_key=endpoint.key(),
                                     config_id=endpoint.config_id, config_fingerprint=model.fingerprint,
                                     max_tokens=ctx.max_output_tokens, timeout=endpoint.timeout_s, gateway=endpoint.gateway,
                                     send_system_prompt=endpoint.send_system_prompt,
                                     extra_body={"thinking": {"type": endpoint.thinking}} if endpoint.thinking else None)
        oracle = config["adapters"][entry["adapter"]].get("oracle", {}).get(record.relative_path) if mode == "oracle" else None
        if mode == "oracle" and not oracle:
            raise ValueError(f"no oracle commands for {record.relative_path}")
        rid = self.episode_id(ctx, entry, record, model.endpoint.config_id if model else mode)
        env_spec = config["environments"][entry["environment"]]
        prof, backend_override = self._resolve_desktop_profile(ctx, env_spec)
        env_kwargs = {"backend": backend_override} if backend_override else {}
        env = environment_from_config(config, entry["environment"], **env_kwargs)
        # Reconcile reported env_profile with the actual backend chosen for this host (never claim linux-kvm on container).
        actual_backend = getattr(env, "backend_name", None) or type(env).__name__.lower()
        if "container" in actual_backend and prof.get("selected") == "linux-kvm":
            prof = {**prof, "selected": "linux-container", "status": "lite-unverified" if prof.get("status") != "lite-aligned" else "lite-aligned"}
        elif "tart" in actual_backend and prof.get("selected") == "macos-qemu":
            prof = {**prof, "selected": "macos-tart", "status": "lite-unverified" if prof.get("status") != "lite-aligned" else "lite-aligned"}
        elif getattr(env, "backend", None) == "redroid" and prof.get("selected") == "android-kvm":
            prof = {**prof, "selected": "android-redroid", "status": "lite-unverified" if prof.get("status") != "lite-aligned" else "lite-aligned"}

        use_warm_pool, max_warm, external_registry = self._warm_pool_config(ctx)
        if use_warm_pool and isinstance(env, (QemuDockerVM, AndroidEnvironment)):
            pool_key = warm_vm_pool_key(env)
            registry = self._get_warm_pool_registry(ctx, max_warm, external_registry=external_registry)
            pool = registry.get_or_create(
                pool_key,
                lambda: environment_from_config(config, entry["environment"], **env_kwargs),
                run_id_prefix=f"w-{env.os_name[:8]}",
                max_warm=max_warm,
            )
            lease = WarmVMLease(pool, env, acquire_timeout=float(env.boot_timeout) + 30.0)
            try:
                out = run_episode(lease, adapter, task, model=client, run_id=rid,
                                  max_steps=int(ctx.options.get("max_steps") or self.max_steps), oracle=oracle)
            finally:
                lease.stop()
        else:
            out = run_episode(env, adapter, task, model=client, run_id=rid,
                              max_steps=int(ctx.options.get("max_steps") or self.max_steps), oracle=oracle)
        out["_env_profile"] = prof
        return out

    def run_task(self, ctx, entry, record, model) -> dict:
        from ...execution.harness_v2 import ProtocolFingerprint
        episode = self._episode(ctx, entry, record, model)
        prof = episode.pop("_env_profile", {})
        steps = episode.get("steps", [])
        usage = episode.get("token_usage") or {}
        returned = episode.get("returned_models") or []
        served = episode.get("served_models") or []
        # A model call that failed cut the episode short: graded, but unscored (as in terminal and swe-patch).
        cut = episode.get("final_action") == "model_error"
        model_errors = [{k: s.get(k) for k in ("step", "http_status", "error", "latency_s")}
                        for s in steps if s.get("action_kind") == "model_error"]
        fp = ProtocolFingerprint(
            model_id=model.endpoint.model_name,
            harness_id=self.harness,
            harness_version="builtin",
            env_profile=str(prof.get("selected") or ctx.options.get("env_profile") or "auto"),
            reasoning_effort=self.effective_reasoning_effort(ctx, model),
            tool_budget=int(ctx.options.get("max_steps") or self.max_steps),
        )
        return {"benchmark_id": entry["benchmark_id"], "provenance": entry["provenance"], "task_kind": self.name,
                "task_id": record.task.task_id, "source_revision": record.task.source_revision,
                "tasks_file_sha256": self.tasks_digest(ctx.root, entry), **model.describe(),
                "prompt_sha256": sha(json.dumps([s.get("prompt_sha256") for s in steps])),
                "task_protocol_hash": sha(json.dumps(episode.get("agent_loop") or {}, sort_keys=True)),
                "protocol_fingerprint_sha256": fp.sha256,
                "env_profile_selected": prof.get("selected"),
                "env_profile_status": prof.get("status"),
                "max_output_tokens": ctx.max_output_tokens, "grader": self.grader_id,
                "reference_in_model_input": episode.get("reference_in_model_input", False),
                "status": "harness_error" if episode.get("harness_error") else "model_error" if cut else "agent_episode",
                "model_errors": model_errors,
                "returned_model": returned[0] if len(returned) == 1 else (returned or None),
                "served_model": served[0] if len(served) == 1 else (served or None),
                "finish_reason": episode.get("final_action"),
                "usage": {"input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
                          "reasoning_tokens": usage.get("reasoning_tokens")},
                "output_truncated": (episode.get("truncated_steps") or 0) > 0,
                "response_sha256": sha(json.dumps([s.get("response_sha256") for s in steps])),
                "latency_s": None, "agent_steps": episode.get("agent_steps"),
                "environment": episode.get("environment"), "harness_error": episode.get("harness_error"),
                "grading": {"verifier": episode.get("verifier"), "verifier_executed": bool(episode.get("verifier"))},
                "passed": None if episode.get("harness_error") or cut else episode.get("passed")}

    def controls(self, ctx, entry, records) -> list[dict]:
        rows = []
        try:
            for record in records:
                for mode, expected in (("negative_control", False), ("oracle", True)):
                    episode = self._episode(ctx, entry, record, None, mode)
                    observed = None if episode.get("harness_error") else episode.get("passed")
                    rows.append({"control": mode, "task_id": record.task.task_id, "expected_pass": expected,
                                 "observed_pass": observed, "ok": observed is expected,
                                 "verifier": episode.get("verifier"), "environment": episode.get("environment"),
                                 "harness_error": episode.get("harness_error")})
        finally:
            self.close_warm_pools(ctx)
        return rows
