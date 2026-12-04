# Software Factory

Software Factory gives coding agents a local workflow for turning approved plans into tested
changes. It plans work as Markdown tickets, runs the project's own checks, and keeps the evidence
with the delivery. It works with Claude Code, Codex, and other runners that can drive the Factory
CLI and return agent results.

## How it works

1. **Plan.** Describe a feature or fix. The Factory writes tickets with acceptance criteria and
   opens finished plans in Plannotator for approval.
2. **Build.** A researcher identifies the existing code, dependencies, and tests. A builder
   implements the ticket on a local branch.
3. **Verify.** The Factory runs the project's configured gates and sends the tested change to a
   fresh reviewer. UI work records a browser check, with screenshots when acceptance depends on
   a visual comparison.
4. **Learn.** Human feedback and recurring failures can produce proposed changes to agent
   instructions. The Factory adopts a proposal only when independent replay shows an improvement
   and preserves passing behavior.

Tickets, shared requirements, and run evidence are ordinary files in the project's checkout.
The Factory prepares a local branch and a pull request draft for each delivery.

## Install

You'll need Git, Python 3.10 or newer, and an agent runner. Install the
[Plannotator CLI](https://github.com/backnotprop/plannotator) for plan approval.

### Claude Code

In Claude Code, add the GitHub marketplace and install Factory.

```text
/plugin marketplace add https://github.com/maajix/software-factory.git
/plugin install factory@software-factory
```

The same install is available from the terminal.

```bash
claude plugin marketplace add https://github.com/maajix/software-factory.git
claude plugin install factory@software-factory --scope user
```

### Codex

Link the skill once, then open Codex in the project you want to work on.

```bash
git clone https://github.com/maajix/software-factory.git
factory_dir="$(cd software-factory && pwd)"
mkdir -p "$HOME/.agents/skills"
ln -s "$factory_dir/codex/skills/factory" "$HOME/.agents/skills/factory"
```

Use `$factory init`, `$factory feature`, and `$factory run` in place of the Claude Code
slash commands.

## Run your first feature

| Step | Claude Code command | What happens |
| --- | --- | --- |
| Initialize | `/factory:init` | Detect project conventions and verify the gates in `.factory/profile.json`. |
| Plan | `/factory:feature <idea>` | Write one or more tickets under `docs/work/` and open Plannotator. |
| Check the board | `/factory:board` | See which issues await approval, are in progress, or are ready for review. |
| Build | `/factory:run` | Work the approved queue and record checks and review for each delivery. |
| Verify the result | `/factory:feature-review <effort> --implemented` | Check the integrated behavior and save the evidence with the tickets. |

Use `/factory:feature revise <effort> <change>` when requirements change. The Factory tracks the
shared contract revision and holds affected tickets until their plans match it. Use
`/factory:learn` to see recurring signals and `/factory:eval` to capture a reproducible improvement.
Use `factory eval compare` to compare paired native staging runs from existing local evidence.
[Benchmark input and output](skills/eval/benchmark.md)

## CLI and other runners

Use a local Factory clone as `factory_dir`, as in the Codex setup above.

```bash
"$factory_dir/bin/factory" --root /path/to/project detect
"$factory_dir/bin/factory" --root /path/to/project board
"$factory_dir/bin/factory" --help
```

The CLI exposes the same board, plan review, gates, and run state used by the built-in
integrations. Runners dispatch the actions from `factory next` and feed complete results back with
`factory record <run> <result> <spawn>` on standard input. The
[Codex skill](codex/skills/factory/SKILL.md) shows that protocol in use.

Project gates and Git conventions live in `.factory/profile.json`. If UI builders need the
`emil-design-eng` skill without a native skill tool, set `review.ui_skill_file` to its local
`SKILL.md`. Use `UI-Proof: screenshots` on a ticket when acceptance requires visual evidence.
The plan approval covers that header. The UI tester runs for a screenshot ticket, a brief marked
`UI: yes`, or an actual change matching `review.ui_paths`. For projects that require an isolated live
stack, configure `review.ui_preflight` with a `repo`, a read-only `cmd`, and optional `requires`.
The probe checks the project's specific stack and any required login or fixture. It exits nonzero
if a prerequisite fails, or prints a `Proof: ...` observation on success. The Factory checks before
research for screenshot tickets, before build for UI declared in research, and before the gates when
the build reveals UI files. The gate record carries the probe evidence alongside the tested commits.
The tester still records browser observations and the required screenshots on the tested checkout.

`factory next --ticket <ticket>` runs one ticket and stops after its outcome. `factory next` works
the queue and can stack on reviewed queue deliveries. New research briefs declare the exact
Factory-pinned SHAs for the affected repos in `BASES`. Build branches and gates keep those SHAs.
After reviewing and merging a delivery, run
`factory confirm-merge <ticket>`. It checks the reviewed commits on each affected repo's configured
`base` ref, records the evidence and marks the ticket done. For a squash or rebase, pass
`--confirmation '…'` with the merge evidence for the affected refs. The integration pipeline owns
umbrella gitlinks. A dependent single-ticket run uses the configured bases after its blockers are done.

`factory pause <run>` holds an active build in place. An outstanding result has unknown agent
liveness and may still arrive while paused. If the operator confirms the old agent has stopped and
needs a retry, use `factory release <run> <stem>` to invalidate its spawn. Use `factory resume <run>`
followed by `factory next`, or `/factory:run resume <run>`, to continue with the same checkout and
evidence. New run records include the loaded plugin manifest version, Git commit when available, and
a hash of the runtime files. A packaged install can deliver tickets and collect learning signals.
Learning runs require a committed Factory source checkout for replay and adoption.

Run `factory recover <archived-run-id>` as the operator to recover the latest archived `needs-human`
run of a ticket still in `needs-human`. First check out the candidate branch in every repo listed
in the archive and the effective base in each remaining configured repo. Recovery requires clean
checkouts and an idle Factory. The ticket plan and contract, branch ownership, target refs, candidate
bases, and dependency stack must still match. If the archive records gate heads, the candidate must
descend from them. Older archives need the original claimed ticket content and the Factory's closing
comment to verify the plan revision.

Recovery returns the new run ID and the adopted commit heads. Continue with `factory next` or
`/factory:run` without a ticket argument. A fresh builder validates the existing candidate using the
archived research brief and current UI skill requirements. The usual gates and fresh reviewers
verify the resulting heads under the loaded runtime and profile. Archived evidence stays in place.
After a delivery, merge and use `factory confirm-merge` as usual. If the candidate or plan is
incompatible, reconcile and reopen the ticket for a fresh `factory next --ticket <ticket>` run.

Set `simple_builder_haiku_first` to `true` in the profile to use Haiku for the first builder on
a fresh `simple` ticket when the runner supports Claude model aliases. Later attempts use Sonnet.
An explicit `models.builder` override takes precedence.

### Memory limits on a prepared Linux host

When the user systemd manager has a `heavy.slice` with `MemoryMax` of at most 10 GiB,
`factory gate` starts its detached runner as a transient user service in that slice.
`factory verify` runs in the same slice, including setup. The slice budget is shared by all
its descendants. The host's `MemoryHigh` and `MemorySwapMax` settings also apply. On other
hosts the commands use their portable execution path. Set `FACTORY_HEAVY=1` to require the
slice. If the slice is configured or required and systemd cannot start the work there, the
command reports an error.

`factory gate` can print `RUNNING` after its nine-minute poll window. Call it again to read
the same round's report. If the transient service stops before writing a report, the poll
exits with an error and points to the runner log and unit journal. After diagnosing the
failure, call `factory gate` again to retry in the slice.
[Systemd transient units](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html)

Docker clients started in the slice share its budget. Builds and containers started by a
separate Docker daemon need their own limits. The 10 GiB ceiling applies to the user slice.
[Docker build and test container limits](docs/docker-memory.md)

### Shared Gate and Verify lock

Gate runners and Verify share `factory-gate.lock` in `$XDG_RUNTIME_DIR`. With that variable
unset, Factory uses `/run/user/<uid>` when available on Linux or a private `/tmp/factory-<uid>`
directory. Use the same runtime directory for the user across checkouts. Verify holds the lock
from before setup through baseline publication. The detached gate runner takes its own lock
and keeps it through report publication, including after the poll client returns `RUNNING`.
Contending work waits up to two hours. A waiting gate writes the lock path to `gate-runner.log`.

Run the new `factory gate` and `factory verify` directly. On Linux, Factory reports an error
when it finds the same lock held by a caller, including through `flock --close` and `heavy`.
For example, replace `flock "$XDG_RUNTIME_DIR/factory-gate.lock" heavy factory verify --no-setup`
with `factory verify --no-setup`. Keep `flock` or `heavy` for independent commands that still need
the lock. Factory supplies `HEAVY_LOCK_HELD=1` to its profile commands when `heavy` uses the
same lock, so it can run inside a gate or setup step. Factory itself always acquires the kernel lock.

A lock holder outside the visible process tree appears as ordinary contention. Keep Factory
outside wrappers that hold the lock and wait for Factory through a separate service.

Before switching launchers, let in-flight Factory 1.2.2 Gate and Verify work finish or stop
its runner and work processes. A legacy Verify under an outer `flock` holds it while the wrapper
is alive. A legacy detached Gate can outlast the wrapper after `RUNNING`, and legacy work
launched directly never takes the shared lock. Check the actual processes or gate service before
starting new work. Finish existing runs with their pinned runtime.

## Development

Run the unit suite from the Factory checkout.

```bash
python3 -m unittest discover -s tests
```

Use a separate Factory checkout to run the queue when developing Factory itself. This keeps
the running engine stable while a builder changes its implementation. Automatic adoption of
an instruction also requires a clean Factory checkout.

- [Ticket format](docs/TICKETS.md)
- [Design](DESIGN.md)
- [Verification](docs/verification.md)
