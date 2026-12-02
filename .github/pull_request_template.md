## What changed

<!-- One line. For a benchmark: id, task count, path (intake / hand-built / re-pin). -->

## Benchmark checklist (skip for other changes)

See [docs/arch/onboarding_sop.md](../docs/arch/onboarding_sop.md). The `benchmarks` CI job checks the first two.

- [ ] Certify record committed: `configs/benchmarks/certified/<id>.json`, from `bench certify <id> --config ... --models <cheap model> --limit 2 [--judge <model>] --output ...`, made after the files were final
- [ ] Only this benchmark's files changed (plus kind registration in `kinds/__init__.py` and `configs/capabilities.json`, if a kind was added)
- [ ] Selection rule and dropped rows (with counts) are in `source.json`
- [ ] License class: <!-- permissive / non-commercial / none-declared (ids and hashes only) -->
- [ ] Upstream scorer ported (commit and license pinned), or why a new rule was needed
- [ ] Controls sampled with `--controls-limit` (terminal / SWE): N = <!-- number -->
- [ ] Not checked, and why: <!-- e.g. desktop controls: no backend on this host -->
- [ ] Paid requests made: <!-- intake agent calls, judge calls, smoke rows, model -->
