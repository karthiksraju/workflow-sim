# Stage 1: harness trust

Why: across 464 agent-run sims, 94 of 161 real failures (58%) came from the
harness, not the product. In two later tests (blind replay on unseen
incidents, and an agent with no context on 10 open-source bugs) the share was
41% and 50%. Each change below targets a measured cause.

| Change | Measured cause it removes |
|---|---|
| Offline switches preset; every blocked call names its caller in `evidence.unsupported` | 18 runs / 11 threads: import-time downloads (litellm, botocore) tripped the guard without saying who called |
| Tuples → lists; other non-JSON values name their JSON path | 9 runs: "expected finite JSON values" with no key |
| `--path`, dropped-`PYTHONPATH` hint | 9 runs: import roots |
| Inline `--inputs`, `--summary` | 3 runs passed inline JSON; full results flooded agent context |
| CPython 3.13; Celery optional | 10 runs: 3.12 lock-in; pinned Celery broke apps that don't use Celery |
| Tracebacks in failures; wall-timeout phase + stack sample; `provenance.runner` | outside agents wrote their own drivers to see tracebacks; INCOMPLETE gave no detail |
| fakeredis without lupa → UNSUPPORTED | blind replay E08: silent false PASS |
| `/proc` socket audit + `ctx.declare_boundary` | saleor: psycopg bypassed the guard; a live DB never showed in evidence |
| `find_library` without ldconfig; seeded `uuid.getnode` | harmless probes made runs UNSUPPORTED |
| dist-info shims, `--dist` | `importlib.metadata.version()` and plugin discovery failed for `--path` trees |
| `doctor` preflight | most harness errors happened once per thread at setup |
| `contrib.django` fresh databases, `ctx.cleanup` | saleor: 16 min of migrations; shared DB broke determinism |

Not in Stage 1: Python 3.11 (crash fencing uses `sys.monitoring`, 3.12+),
interleaving synchronous code, a wheel on PyPI.
