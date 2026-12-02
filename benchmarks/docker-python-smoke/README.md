# Docker Python smoke benchmark

This fixture is a small, deterministic harness protocol check. Build it with
an immutable tag or digest, place that digest in a harness config, then run:

```bash
docker build -t dynbench/docker-python-smoke:local benchmarks/docker-python-smoke
docker image inspect dynbench/docker-python-smoke:local --format '{{.RepoDigests}}'
dynbench harness run --config configs/examples/harness.example.json \
  --task benchmarks/docker-python-smoke/task.json
```

The local tag is only for development. Published evidence must use the
resulting `repo@sha256:...` digest.
