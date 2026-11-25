# Paired native staging comparisons

Run the local comparison with Python 3.10 or newer. Paths are relative to the current directory.

```sh
python3 -B bin/factory eval compare experiment.json matched.jsonl --controlled controlled.jsonl
```

The command writes JSON to standard output. It reads the three supplied files independently of
the project checkout. It uses no provider, starts no agents, and records no evaluation or run.
Exit 0 means the comparison is descriptive, exit 1 accompanies a comparison with missing
evidence or a paired quality loss, and exit 2 means an input or read error.

## Manifest

Use an experiment manifest prepared before the comparison. Each normal case identifies a
`ticket` and a positive integer `repeat`. Its two `trials` values are the exact `trial` strings
in the JSONL. A controlled replay has its own `trial` and `arm`. Trial labels must be unique
throughout the manifest. This example shows the required shape with placeholder values.

```json
{
  "treatment": "simple_builder_haiku_first",
  "attestation": "Frozen ticket, gates, held-out command, clean start and native runner settings. The held-out audit ran on the delivered HEAD.",
  "runner": {
    "id": "pinned-native-runner",
    "provider_cap_usd": 1,
    "timeout_seconds": 120,
    "models": {"research": "provider-research", "standard": "provider-standard", "small": "provider-small"},
    "researcher": "research",
    "reviewer": "standard",
    "retry_builder": "standard"
  },
  "arms": {
    "baseline": {"factory_revision": "1111111111111111111111111111111111111111", "profile_enabled": false, "first_builder": "standard", "runner": "pinned-native-runner"},
    "candidate": {"factory_revision": "2222222222222222222222222222222222222222", "profile_enabled": true, "first_builder": "small", "runner": "pinned-native-runner"}
  },
  "cases": [{
    "ticket": "fixture",
    "repeat": 1,
    "starting_revision": "3333333333333333333333333333333333333333",
    "starting_clean": true,
    "difficulty": "simple",
    "workload": "frozen fixture and approved ticket reference",
    "required_gates": ["unit", "runtime"],
    "heldout_check": "frozen independent behavior check reference",
    "trials": {"baseline": "fixture-off-1", "candidate": "fixture-on-1"}
  }]
}
```

For controls, add a top-level `controls` array with the same case fields, using `trial` and `arm`
in place of `trials`. The optional `factory_checkout_baseline` is a full Git SHA for the experiment
owner's reference checkout. Use the runner's ID and attestation to pin its version, permissions,
orchestrator settings and inputs to reproducible references. Extra rows, missing pairs, reused
transcript run IDs, and contradictions remain visible. The manifest's attestations cover facts
the legacy export omits, including the clean starting checkout, full Factory pin behind its
abbreviation, approved workload, check definitions, and binding of a legacy held-out result to HEAD.

## Native staging JSONL

Use one redacted native staging audit object per launcher attempt. Each row contains the trial,
ticket, start revision, difficulty, Factory stamp, profile flag and native runner indicators.
The `session` holds the label, exit, elapsed seconds and budget cap. Preserve the Factory terminal
state, rounds, role calls, agent models, result provenance, estimated list cost and reported usage.
For delivery, include the gate rounds and runtime proof, delivered and reviewed HEAD, draft flags,
`feature-evidence` summary and `heldout_at_head` result. Include the independent check's
`heldout_at_head.head` where available. A launcher timeout uses `session.exit: "timed-out"`.

This reader supports the single-checkout native staging format with research, build, independent
review and a `runtime` gate. Factory's archived gate reports, hook results and
`feature-evidence` remain the source for the evidence summarized by the export. This comparison
does not open those archives, verify contract revisions or submodule checkouts, execute held-out
checks, or establish billing. Record reusable findings through `factory eval report` with a
reference to the report and the commands needed to reproduce it.

Ordinary failed, blocked and timed-out attempts contribute available time and cost. Missing
values stay visible and prevent the affected aggregate or comparison. Controlled attempts are
reported separately. Cost means the launcher's estimated list cost per qualifying delivery,
including spend on failed attempts. Reported model usage retains its original fields.
The wall median uses launcher duration and excludes work done after the launcher stopped.
Choose a primary metric, minimum effect and acceptable quality limits before collecting evidence.
Sparse paired samples and controlled retries provide limited evidence for rollout decisions.
