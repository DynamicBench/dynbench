# Security Policy

DynBench executes untrusted model-generated code, shell commands, and external agent harnesses inside isolated containers and VMs. We take sandbox isolation and credential boundaries seriously.

## Security Model & Boundaries

- **Credentials never enter task containers**: API keys live in host `.env` or environment variables and are never written into committed configs, container images, or build logs.
- **Offline grading by default**: Code and script graders run with `--network none` and isolated read-only/ephemeral workspaces unless an allowlisted sidecar or proxy is explicitly declared.
- **Public vs. private state isolation**: `.env`, `.local/`, `data/benchmarks/`, raw prompts, and raw model answers are gitignored and checked by `scripts/site/site_sync.py --leak-check` before any site artifact or archive is published.

## Reporting a Vulnerability

**Please do not report security vulnerabilities via public GitHub issues.**

Instead, please use **GitHub Private Vulnerability Reporting** ("Security" → "Advisories" → "Report a vulnerability" in this repository) or contact the repository maintainers directly. Include:

- Affected component or CLI command (for example container runner, layered image builder, harness proxy, or site sync leak gate)
- Minimal reproduction steps or proof-of-concept
- Potential impact (container escape, path traversal, command/Dockerfile injection, credential disclosure)

We aim to acknowledge reports within 72 hours and coordinate a fix before public disclosure.
