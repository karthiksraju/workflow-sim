# workflow-sim

Run Python async/Celery workflows with virtual time, retries and failures. Check
what they wrote or delivered, including duplicate effects and unfinished work.
Each run uses a fresh process.

**Alpha · CPython 3.12–3.13 · Linux and macOS · [MIT license](LICENSE).**
The repository is public. Install from GitHub; there is no PyPI release yet.

You supply real workflow code, models of its external systems, and assertions.
`PASS` means those assertions held in the modeled execution. It does not certify
the live system.

## The path from workflow to verdict

```mermaid
flowchart LR
    A["Real workflow code"] --> B["Adapter<br/>controlled boundaries + assertions"]
    B --> C["Fresh process<br/>virtual time + failures"]
    C --> D["Evidence<br/>actual content vs expected"]
    D --> E["Integrity-checked verdict"]
```

## Try the installed package

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then create a
trial project. uv obtains a compatible Python and manages the environment:

```sh
uv init --bare --python '>=3.12,<3.14' workflow-sim-trial
cd workflow-sim-trial
uv add --dev 'workflow-sim[celery] @ git+https://github.com/karthiksraju/workflow-sim.git@v0.1.0a6'
uv run workflow-sim workflow_sim.examples.retry:build --duration 10 --output result.json
```

In an existing uv project, use the same `uv add --dev` command. Its Python requirement
must fit the `>=3.12,<3.14` range. Celery is an extra: install `workflow-sim[celery]`
for Celery apps (5.6.x); plain asyncio apps need no Celery at all. Commit the application's `uv.lock` to
retain its resolved dependencies. Dev dependencies still share uv's version
resolution; if the application's Celery or Python requirements conflict, use a
separate trial environment rather than changing the application's constraints.

The receiver commits a delivery but loses its acknowledgement. The workflow
retries five virtual seconds later. The result should be `PASS`: one delivery of
`invoice-42` for amount `1200`, after two attempts.

Enable the duplicate-delivery bug:

```sh
printf '{"broken": true}\n' > broken.json
uv run workflow-sim workflow_sim.examples.retry:build --inputs broken.json --duration 10
```

This returns `ASSERTION_FAILED` (exit 1): two deliveries where one was expected.
Read the `actual` and `expected` values in the result.

To certify a scenario across hermeticity, repeat determinism, multiple
tie-breaking schedules (`fifo`, `reverse`, and seeded `random`), and its
negative control in one command:

```sh
uv run workflow-sim verify workflow_sim.examples.retry:build --duration 10 --broken-inputs '{"broken": true}' --summary
```

`verify` returns `CERTIFIED` only when all five gates pass, `PASS_UNCONTROLLED`
when no negative control was supplied, and `FAILED` with a reproducible
counterexample command if any repeat diverges, any explored schedule fails, or
the negative control fails to trigger `ASSERTION_FAILED`.

## Agent setup

The [workflow-sim skill](skills/workflow-sim/SKILL.md) guides an agent through
installation, adapting a real workflow, reproducing its failure and checking the
fix. It includes evidence requirements and the limits of a PASS result.

Install the `skills/workflow-sim` folder into your agent's skill directory, or
point the agent directly at its `SKILL.md`. Keep a checkout of the library revision
you use: the skill reads its contracts and examples. Alpha 5 is the first tag
that includes the skill, uv setup and MIT package metadata. Keep the installed
skill checkout separate if you need to inspect an older tag. For agents that use
`~/.agents/skills`, and have no workflow-sim skill installed, run from this
repository root:

```sh
mkdir -p ~/.agents/skills
ln -s "$PWD/skills/workflow-sim" ~/.agents/skills/workflow-sim
```

Use your agent's configured skill directory if different. Example request: “Use workflow-sim to
reproduce duplicate refunds in this project and validate the fix.”

## Before the first real run

```sh
uv run workflow-sim doctor my_adapter:build --project-dir . --path src
```

`doctor` checks the interpreter, Celery support and fakeredis/lupa, then runs the
adapter at t=0 in the guarded worker and prints a `FIX:` line for each problem:
modules missing from the worker's path, blocked import-time calls (with the
caller), non-JSON check values, package metadata a source tree lacks, standard
library modules removed in 3.12/3.13. `doctor` and normal runs both take `--path
DIR` for extra import roots (the worker ignores `PYTHONPATH`) and `--dist
NAME=VERSION` for an uninstalled tree that reads its own version. A normal run
also takes `--summary` to print a short result instead of the full JSON.

## Connect a workflow

For Celery applications, start with the [Celery adapter guide](docs/adapters.md#existing-celery-applications)
and its [fixed/broken example](docs/examples.md#celery-retry-preserve-the-queued-payload).

An adapter calls your application and registers final-state checks:

```python
import asyncio


def build(ctx):
    stored = []

    async def process():
        await asyncio.sleep(120)
        stored.append({"job": "42", "status": "complete"})

    ctx.at(0, "process-job", process)
    ctx.expect("stored result", lambda: stored,
               [{"job": "42", "status": "complete"}])
```

Save this as `my_adapter.py`, then run from that directory:

```sh
uv run workflow-sim my_adapter:build --duration 180
```

Replace `process` with your application's entrypoint and `stored` with a model
of its storage boundary. The [tester guide](docs/try-the-alpha.md) walks through
choosing a failure, seeding existing state and testing the assertion with a bug.
The [example catalog](docs/examples.md) covers billing, fulfillment, ingestion,
documents, monitoring and meetings. Each has a corrected and broken version.

## Read the result

| Outcome | Meaning |
| --- | --- |
| `PASS` | Work completed within the horizon; every registered check matched. |
| `ASSERTION_FAILED` | Execution completed but at least one value differed. |
| `INCOMPLETE` | Timeout, budget, outstanding work, dropped timers or no checks. |
| `UNSUPPORTED` | A blocked boundary or unsupported runtime feature was encountered. |
| `HARNESS_ERROR` | Adapter exception, task/callback failure or invalid worker result. |

Results include checks, a causal event ledger, execution health and provenance.
[Contracts](docs/contracts.md) define verdict precedence, CLI exit codes and hashes.
[Alpha 5](docs/alpha5.md) aligns installation, licensing and the skill.
[Alpha 4 migration](docs/alpha4.md) covers calendar origins and previously
unaccounted publication paths whose old PASS results need rerunning.

## Limits

Use trusted adapters in a disposable environment without production credentials.
Process cleanup and network guards are not a security sandbox; files, environment
variables and native extensions remain accessible. See [security](SECURITY.md).
On Linux the worker also audits open sockets, so a C client (libpq, for example)
that connects around the Python guard makes the run `UNSUPPORTED` unless the
adapter declares that service with `ctx.declare_boundary`.

The scheduler models supported asyncio, thread-pool and Celery behavior. It does
not reproduce a live broker, database or every thread interleaving. The default
wall timeout is 30 seconds; it cannot undo an external effect already started.
There is no memory or filesystem quota. Assertions and boundary models need their
own validation.

[Architecture](docs/architecture.md) · [Evidence and gaps](docs/validation.md) ·
[Contributing](CONTRIBUTING.md) · [Release process](docs/releases.md)
