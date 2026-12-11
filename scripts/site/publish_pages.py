#!/usr/bin/env python3
"""Build, leak-check, and publish DynBench's static site (`site/dist`) to Vercel or GitHub Pages.

Portable by design:
- Supports Vercel REST deployment (``--provider vercel --project <name> --site-url <url> --base / --prod``)
  or any GitHub Pages repository (``--provider github --target-repo <owner/repo> --site-url <url> --base /<repo>``).
- Runs ``scripts/site/site_sync.py --leak-check site/dist`` as a mandatory gate before publishing.
- Publishes ONLY the sanitized static ``site/dist`` tree — never source code, ``.env``, ``.local/``, or private task text.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SITE = ROOT / "site"
DIST = SITE / "dist"


class _VercelHTTPError(RuntimeError):
    def __init__(self, status: int, message: str, body: dict | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _load_privacy():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "dynbench_core_privacy", ROOT / "src" / "dynbench" / "core" / "privacy.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PRIVACY = _load_privacy()


def _load_env_key(name: str) -> str | None:
    return _PRIVACY.read_env_value(name, root=ROOT)


def _vercel_opener() -> urllib.request.OpenerDirector:
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or _load_env_key("DYNBENCH_DATA_PROXY")
    if proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
    return urllib.request.build_opener()


def _vercel_api(token: str, method: str, path: str, *, body: bytes | dict | None = None,
                headers: dict | None = None, timeout: int = 60) -> dict:
    url = f"https://api.vercel.com{path}"
    hdrs = {"Authorization": f"Bearer {token}", "User-Agent": "DynBench-Publisher/1.0", **(headers or {})}
    data: bytes | None
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    else:
        data = body
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _vercel_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as err:
        try:
            raw_err = err.read().decode("utf-8", "replace") if getattr(err, "fp", None) is not None else ""
            code = err.code
        finally:
            if getattr(err, "fp", None) is not None:
                err.close()
        try:
            parsed_err = json.loads(raw_err)
        except ValueError:
            parsed_err = None
        raise _VercelHTTPError(code, f"Vercel API {method} {path} failed ({code}): {raw_err[:400]}", body=parsed_err) from None


def _deploy_vercel_rest(token: str, dist: Path, project: str, *, team_id: str | None = None, prod: bool = True) -> dict:
    """Upload sanitized static dist/ directly via Vercel REST API (no npm/CLI required)."""
    if not team_id:
        me = _vercel_api(token, "GET", "/v2/user")
        team_id = (me.get("user") or {}).get("defaultTeamId")
    qs = f"?teamId={urllib.parse.quote(str(team_id), safe='')}" if team_id else ""

    # Prepare static-only vercel.json (headers + trailingSlash, no buildCommand)
    static_cfg = {
        "trailingSlash": True,
        "headers": [
            {"source": "/data/manifest.json", "headers": [{"key": "Cache-Control", "value": "public, max-age=0, must-revalidate"}]},
            {"source": "/data/(.*)", "headers": [{"key": "Cache-Control", "value": "public, max-age=300, stale-while-revalidate=600"}]},
        ],
    }
    cfg_bytes = (json.dumps(static_cfg, indent=2) + "\n").encode("utf-8")

    files_to_upload: list[tuple[str, bytes, str]] = []
    for p in sorted(dist.rglob("*")):
        if p.is_file():
            rel = p.relative_to(dist).as_posix()
            if rel == "vercel.json":
                continue
            raw = p.read_bytes()
            files_to_upload.append((rel, raw, hashlib.sha1(raw).hexdigest()))
    files_to_upload.append(("vercel.json", cfg_bytes, hashlib.sha1(cfg_bytes).hexdigest()))

    # Deduplicate by SHA1 and use two-phase Vercel deployment:
    # 1) Submit manifest of {file, sha, size} so Vercel reuses already-uploaded blobs.
    # 2) Only send missing SHAs (inlined when compact, or uploaded via /v2/files when large).
    unique_blobs: dict[str, bytes] = {sha: raw for _, raw, sha in files_to_upload}
    manifest = [{"file": rel, "sha": sha, "size": len(raw)} for rel, raw, sha in files_to_upload]

    def _build_payload(file_entries: list[dict]) -> dict:
        body: dict = {
            "name": project,
            "project": project,
            "files": file_entries,
            "projectSettings": {
                "framework": None,
                "buildCommand": None,
                "installCommand": None,
                "outputDirectory": None,
            },
        }
        if prod:
            body["target"] = "production"
        return body

    def _upload_one(item: tuple[str, bytes]) -> None:
        sha, raw = item
        for attempt in range(3):
            try:
                _vercel_api(
                    token, "POST", f"/v2/files{qs}",
                    body=raw,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(len(raw)),
                        "x-vercel-digest": sha,
                    },
                    timeout=90,
                )
                return
            except _VercelHTTPError as err:
                if err.status in (400, 401, 403, 404, 429) or attempt == 2:
                    raise
                time.sleep(1.5 * (attempt + 1))
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(1.5 * (attempt + 1))

    sep = "&" if qs else "?"
    deploy_path = f"/v13/deployments{qs}{sep}skipAutoDetectionConfirmation=1"
    print(f"[3/4] Submitting {len(files_to_upload)} files ({len(unique_blobs)} unique blobs) to Vercel ({project}) ...")
    try:
        dep = _vercel_api(token, "POST", deploy_path, body=_build_payload(manifest), timeout=120)
    except _VercelHTTPError as err:
        err_obj = (err.body or {}).get("error") if isinstance(err.body, dict) else None
        missing = set((err_obj or {}).get("missing") or []) if isinstance(err_obj, dict) else set()
        if err.status != 400 or not missing:
            raise
        missing_bytes = sum(len(raw) for _, raw, sha in files_to_upload if sha in missing)
        if missing_bytes <= 3_500_000:
            print(f"[3/4] Inlining {len(missing)} changed/new blob(s) ({missing_bytes // 1024} KiB) directly in deployment ...")
            inlined = [
                (
                    {"file": rel, "data": base64.b64encode(raw).decode("ascii"), "encoding": "base64"}
                    if sha in missing
                    else {"file": rel, "sha": sha, "size": len(raw)}
                )
                for rel, raw, sha in files_to_upload
            ]
            dep = _vercel_api(token, "POST", deploy_path, body=_build_payload(inlined), timeout=180)
        else:
            print(f"[3/4] Uploading {len(missing)} missing blob(s) ({missing_bytes // 1024} KiB) to Vercel ...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
                list(pool.map(_upload_one, [(sha, unique_blobs[sha]) for sha in missing if sha in unique_blobs]))
            dep = _vercel_api(token, "POST", deploy_path, body=_build_payload(manifest), timeout=120)
    dep_id = dep.get("id")
    state = dep.get("readyState") or dep.get("status")
    deadline = time.time() + 180
    while dep_id and state not in ("READY", "ERROR", "CANCELED") and time.time() < deadline:
        time.sleep(2)
        dep = _vercel_api(token, "GET", f"/v13/deployments/{dep_id}{qs}")
        state = dep.get("readyState") or dep.get("status")
    if state != "READY":
        raise RuntimeError(f"Vercel deployment {dep_id} ended in state {state}: {dep.get('errorMessage')}")
    aliases = dep.get("alias") or []
    best = next((a for a in aliases if a == f"{project}.vercel.app"), aliases[0] if aliases else dep.get("url"))
    return {
        "ok": True,
        "provider": "vercel-rest",
        "project": project,
        "deployment_id": dep_id,
        "state": state,
        "files_deployed": len(manifest),
        "page_url": f"https://{best}" if best and not str(best).startswith("http") else best,
        "aliases": [f"https://{a}" for a in aliases],
    }


def run(cmd: list[str], *, cwd: Path | None = None, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, check=check)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build, leak-check, and publish sanitized site/dist to GitHub Pages (default) or static hosting")
    ap.add_argument("--provider", choices=["github", "vercel", "netlify", "cloudflare"], default="github",
                    help="Target static hosting provider (default: github)")
    ap.add_argument("--target-repo", default="DynamicBench/dynbench", help="GitHub repo in OWNER/NAME form (used when --provider github)")
    ap.add_argument("--project", default="dynbench-site", help="Project/site name for Vercel/Netlify/Cloudflare")
    ap.add_argument("--site-url", default="https://dynamicbench.github.io", help="Public origin URL")
    ap.add_argument("--base", default=None, help="URL base path (default: /<repo> for GitHub Project Pages; / for root hosting)")
    ap.add_argument("--branch", default="gh-pages", help="Target Pages branch when --provider github")
    ap.add_argument("--create-public", action="store_true", help="Create the target public GitHub repo if it does not exist")
    ap.add_argument("--prod", action="store_true", help="Deploy to production (Vercel/Netlify)")
    ap.add_argument("--team-id", help="Optional Vercel teamId (auto-detected from VERCEL_TOKEN user profile if omitted)")
    ap.add_argument("--restore-local", action="store_true", help="Rebuild local /dynbench dist after root-path deploy")
    ap.add_argument("--dry-run", action="store_true", help="Build and leak-check only; do not publish")
    args = ap.parse_args(argv)
    if args.base is None:
        if args.provider == "github" and args.target_repo:
            args.base = "/" + args.target_repo.rstrip("/").split("/")[-1]
        else:
            args.base = "/"

    env = {**os.environ, "SITE_URL": args.site_url.rstrip("/"), "SITE_BASE": args.base}
    print(f"[1/4] Building site ({args.provider}) with SITE_URL={env['SITE_URL']} SITE_BASE={env['SITE_BASE']} ...")
    res = run(["npm", "run", "build"], cwd=SITE, env=env, check=False)
    if res.returncode != 0:
        sys.stderr.write(res.stdout + "\n" + res.stderr)
        return res.returncode

    print("[2/4] Running mandatory leak check on site/dist ...")
    leak = run([sys.executable, str(ROOT / "scripts/site/site_sync.py"), "--leak-check", str(DIST)], cwd=ROOT, env=env, check=False)
    print(leak.stdout.strip())
    if leak.returncode != 0:
        sys.stderr.write(leak.stderr)
        return leak.returncode

    if args.dry_run:
        print("[dry-run] Build and leak-check passed; skipping publish.")
        return 0

    def _maybe_restore_local() -> int:
        if args.restore_local and args.base != "/dynbench":
            print("[4/4] Restoring local /dynbench static build ...")
            rebuilt = run(["npm", "run", "build"], cwd=SITE, env={**os.environ, "SITE_URL": "https://dynamicbench.github.io", "SITE_BASE": "/dynbench"}, check=False)
            if rebuilt.returncode != 0:
                sys.stderr.write("Local /dynbench rebuild failed:\n" + rebuilt.stdout + "\n" + rebuilt.stderr)
                return rebuilt.returncode
        return 0

    if args.provider == "vercel":
        token = _load_env_key("VERCEL_TOKEN")
        if token:
            try:
                result = _deploy_vercel_rest(token, DIST, args.project, team_id=args.team_id, prod=args.prod)
            finally:
                rc = _maybe_restore_local()
            print(json.dumps(result, indent=2))
            return rc
        cmd = ["npx", "--yes", "vercel", "deploy", str(DIST), "--name", args.project, "--yes"]
        if args.prod:
            cmd.append("--prod")
        print(f"[3/4] Deploying sanitized site/dist to Vercel ({args.project}) ...")
        try:
            dep = run(cmd, cwd=ROOT, check=False)
        finally:
            rc = _maybe_restore_local()
        if dep.returncode != 0:
            sys.stderr.write(dep.stdout + "\n" + dep.stderr)
            return dep.returncode
        url = next((line.strip() for line in reversed(dep.stdout.splitlines()) if line.strip().startswith("http")), None)
        print(json.dumps({"ok": True, "provider": "vercel", "project": args.project, "page_url": url}, indent=2))
        return rc

    if args.provider == "netlify":
        cmd = ["npx", "--yes", "netlify-cli", "deploy", "--dir", str(DIST)]
        if args.prod:
            cmd.append("--prod")
        try:
            dep = run(cmd, cwd=ROOT, check=False)
        finally:
            rc = _maybe_restore_local()
        if dep.returncode != 0:
            sys.stderr.write(dep.stdout + "\n" + dep.stderr)
            return dep.returncode
        print(dep.stdout)
        return rc

    if args.provider == "cloudflare":
        cmd = ["npx", "--yes", "wrangler", "pages", "deploy", str(DIST), "--project-name", args.project]
        try:
            dep = run(cmd, cwd=ROOT, check=False)
        finally:
            rc = _maybe_restore_local()
        if dep.returncode != 0:
            sys.stderr.write(dep.stdout + "\n" + dep.stderr)
            return dep.returncode
        print(dep.stdout)
        return rc

    if not args.target_repo:
        sys.stderr.write("--target-repo is required when --provider github\n")
        return 2

    # Ensure target repo exists
    view = run(["gh", "repo", "view", args.target_repo, "--json", "name,visibility"], check=False)
    if view.returncode != 0:
        if not args.create_public:
            sys.stderr.write(f"Target repo {args.target_repo} not found (pass --create-public to create it).\n")
            return 1
        print(f"[3/4] Creating public Pages repo {args.target_repo} ...")
        run(["gh", "repo", "create", args.target_repo, "--public",
             "--description", "DynBench public static site & dynamic benchmark status dashboard (sanitized build only)"])

    # Push ONLY sanitized site/dist as an orphan commit on args.branch
    head_sha = run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT).stdout.strip()
    print(f"[3/4] Publishing sanitized site/dist (source {head_sha}) to {args.target_repo}@{args.branch} ...")
    with tempfile.TemporaryDirectory(prefix="dynbench-pages-") as tmp:
        stage = Path(tmp) / "pub"
        shutil.copytree(DIST, stage)
        (stage / ".nojekyll").write_text("", encoding="utf-8")
        run(["git", "init", "-b", args.branch], cwd=stage)
        run(["git", "config", "user.name", "DynBench Publisher"], cwd=stage)
        run(["git", "config", "user.email", "noreply@dynbench.local"], cwd=stage)
        run(["git", "add", "-A"], cwd=stage)
        run(["git", "commit", "-m", f"Publish DynBench static site ({head_sha})"], cwd=stage)
        token = run(["gh", "auth", "token"]).stdout.strip()
        askpass = Path(tmp) / "askpass.sh"
        askpass.write_text("#!/bin/sh\necho \"$GH_PUSH_TOKEN\"\n", encoding="utf-8")
        askpass.chmod(0o700)
        remote = f"https://x-access-token@github.com/{args.target_repo}.git"
        push_env = {**os.environ, "GIT_ASKPASS": str(askpass), "GIT_TERMINAL_PROMPT": "0", "GH_PUSH_TOKEN": token}
        push = run(
            ["git", "-c", "http.postBuffer=524288000", "-c", "http.version=HTTP/1.1",
             "push", "--force", remote, f"HEAD:{args.branch}"],
            cwd=stage, env=push_env, check=False,
        )
        if push.returncode != 0:
            # Redact token if push failed (guard empty token so replace("", "***") never corrupts output)
            err = push.stderr or ""
            if token:
                err = err.replace(token, "***")
            sys.stderr.write(f"Push failed: {err}\n")
            _maybe_restore_local()
            return 1

    print("[4/4] Enabling GitHub Pages on target repository ...")
    enable = run([
        "gh", "api", "-X", "POST", f"repos/{args.target_repo}/pages",
        "-f", f"source[branch]={args.branch}", "-f", "source[path]=/",
    ], check=False)
    if enable.returncode != 0 and "already exists" not in (enable.stderr + enable.stdout).lower():
        run([
            "gh", "api", "-X", "PUT", f"repos/{args.target_repo}/pages",
            "-f", f"source[branch]={args.branch}", "-f", "source[path]=/",
        ], check=False)
    info = run(["gh", "api", f"repos/{args.target_repo}/pages"], check=False)
    page_url = None
    if info.returncode == 0:
        try:
            page_url = json.loads(info.stdout).get("html_url")
        except ValueError:
            pass
    rc = _maybe_restore_local()
    base_clean = "" if args.base in ("", "/") else "/" + args.base.strip("/")
    print(json.dumps({
        "ok": True,
        "target_repo": args.target_repo,
        "branch": args.branch,
        "source_commit": head_sha,
        "page_url": page_url or f"{args.site_url.rstrip('/')}{base_clean}/",
    }, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
