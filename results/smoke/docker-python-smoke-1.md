# Docker smoke run

This is a real local Docker run using the pinned image built from
`benchmarks/docker-python-smoke/Dockerfile`.

- Harness: `docker-python-smoke/v1`
- Task: `docker-python-smoke-001`
- Environment: Linux Docker, network disabled
- Image digest: `sha256:b13ecdec09c17931b061dd8e01d3c31cc35ed476af5c118f7816f68c3c7aa510`
- Status: `completed`
- Exit code: `0`
- Trace events: `fixture_complete`
- Recovery check: rerunning `run-id=docker-python-smoke-1` reused the saved evidence without starting another container.
- Base image: `python@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f`.

This is a protocol smoke run, not a benchmark score or SOTA-Fail admission.
