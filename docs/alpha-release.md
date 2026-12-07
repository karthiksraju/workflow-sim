Alpha 6 for CPython 3.12–3.13 on Linux and macOS, under the MIT license.

Install with `uv add --dev 'workflow-sim @ git+https://github.com/karthiksraju/workflow-sim.git@v0.1.0a6'`
for asyncio workflows, or `workflow-sim[celery]` for Celery 5.6.x applications.
README, skill and package metadata all select `v0.1.0a6`.

### Highlights

- **Sealed virtual time and worker environment:** virtualizes `time.monotonic()`,
  `time.monotonic_ns()`, `time.perf_counter()`, `time.perf_counter_ns()`, and
  synchronous `time.sleep()` inside owned executions (keeping stdlib internal
  polling on the real OS clock and rejecting blocking `time.sleep()` inside a
  running private event loop as `UNSUPPORTED`), pins worker `TZ=UTC`, and guards
  `os.popen` / `os.exec*`.
- **Celery fidelity:** preserves `headers` immutably across retries, honors
  per-call `serializer`, propagates `parent_id`/`root_id`, and returns a virtual
  `AsyncResult` backed by simulated task state (rejecting blocking pending `.get()`
  as sticky `UNSUPPORTED`).
- **Multi-schedule exploration and certification (`workflow-sim verify`):**
  adds deterministic `fifo`, `reverse`, and seeded `random` tie-breaking across
  items, Celery tasks, parked loops, and equal-deadline asyncio timers, plus
  five-gate verification (baseline `PASS`, hermeticity, identical-seed repeat
  determinism, multi-schedule robustness, and negative-control sensitivity).
- **Harness trust & diagnostics:** adds `/proc` C-socket audit and
  `ctx.declare_boundary`, `fakeredis` missing-Lua detection, `workflow-sim doctor`,
  `--path`/`--dist`/`--summary`, `ctx.cleanup`, `workflow_sim.contrib.django`
  fresh-database helpers, trimmed application tracebacks, wall-timeout
  phase/stack diagnostics, and adapter import-closure provenance (`closure_sha256`).

### Verification scope

Release gates cover installed wheels on Linux and macOS, minimal no-Celery and
`[celery]` consumers, seven fixed/broken example pairs, four real Linux
prefork/Redis Celery comparisons, and ten targeted runtime mutations. Local
pre-release verification also matched 102/102 pinned meeting-consumer scenarios
(`73 PASS`, `29 ASSERTION_FAILED`, 0 check/health/step diffs).

Assets are promoted from the tested commit's CI without rebuilding. Verify them
with `sha256sum -c SHA256SUMS` (or `shasum -a 256 -c SHA256SUMS` on macOS).
