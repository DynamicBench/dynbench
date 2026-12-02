# Example third-party agent harness

A stand-in for an agent written by someone else. It follows only the public
`harness/v1` contract (`/input/task.json` in, `/output/result.json` out) and is
built from its own Dockerfile, separate from the DynBench pilot images.

```bash
docker build -t byo-agent:local examples/byo-agent
# put the printed image ID into harness.json (image: byo-agent@sha256:...)
dynbench pilot harness --harness examples/byo-agent/harness.json --limit 2
```

To run it through the magpie gateway instead, with no host credential in the
container, use `harness.gateway.json` and a gateway config (see
`configs/examples/gateway.magpie.example.json`). The container joins the
internal `dynbench-gateway` network and gets only `OPENAI_BASE_URL` and a
temporary key held to one `provider/model`, revoked when the run ends:

```bash
dynbench pilot harness --harness examples/byo-agent/harness.gateway.json \
  --gateway .local/configs/gateway.magpie.local.json --limit 1
```

The agent sees only the answer-blind task payload. DynBench grades its
`answer` / `code` with the same exact-match rules and the same Docker code
grader used for API models.
