"""Compare redacted native staging exports without opening or executing their evidence."""
from collections import Counter, defaultdict
import json
import math
import re
from statistics import median

from .util import FactoryError, read_json

ARMS = ("baseline", "candidate")
BLOCKED = ("blocked", "needs-info", "needs-human")
STATES = ("delivered", "blocked", "failed", "timed-out", "unknown")


def text(value):
    return isinstance(value, str) and bool(value.strip())


def sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def count(value):
    return type(value) is int and value >= 0


def number(value):
    return type(value) in (int, float) and value >= 0 and math.isfinite(value)


def obj(value):
    return value if isinstance(value, dict) else {}


def objects(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def read_rows(path):
    if path is None:
        return []
    rows = []
    with path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("expected an object")
                rows.append(row)
            except ValueError as error:
                raise FactoryError(f"{path}:{line_no}: {error}") from error
    return rows


def validate_plan(plan):
    arms, runner = obj(plan.get("arms")), obj(plan.get("runner"))
    if (set(arms) != set(ARMS) or not text(plan.get("treatment")) or not text(plan.get("attestation"))
            or not all(text(runner.get(key)) for key in ("id", "researcher", "reviewer", "retry_builder"))
            or not number(runner.get("provider_cap_usd")) or not number(runner.get("timeout_seconds"))
            or not runner["timeout_seconds"]):
        raise ValueError("manifest needs two arms, treatment, attestation and a pinned runner with limits and roles")
    if "factory_checkout_baseline" in plan and not sha(plan["factory_checkout_baseline"]):
        raise ValueError("manifest Factory checkout baseline must be a full Git SHA")
    aliases = [runner[key] for key in ("researcher", "reviewer", "retry_builder")]
    for arm in arms.values():
        if (not isinstance(arm, dict) or not sha(arm.get("factory_revision"))
                or type(arm.get("profile_enabled")) is not bool
                or not text(arm.get("first_builder")) or not text(arm.get("runner"))):
            raise ValueError("each arm needs a full Factory pin, runner ID, boolean profile and first builder")
        aliases.append(arm["first_builder"])
    if not all(text(obj(runner.get("models")).get(alias)) for alias in aliases):
        raise ValueError("manifest needs an effective provider model ID for every role alias")

    cases, controls = plan.get("cases"), plan.get("controls", [])
    if not isinstance(cases, list) or not cases or not isinstance(controls, list):
        raise ValueError("manifest needs a nonempty cases list and an optional controls list")
    for case in cases + controls:
        if not isinstance(case, dict):
            raise ValueError("manifest cases and controls must be objects")
        gates = case.get("required_gates")
        if (not all(text(case.get(key)) for key in ("ticket", "workload", "heldout_check", "difficulty"))
                or not count(case.get("repeat")) or not case["repeat"] or not sha(case.get("starting_revision"))
                or case.get("starting_clean") is not True or not isinstance(gates, list)
                or not all(text(gate) for gate in gates) or len(gates) != len(set(gates)) or "runtime" not in gates):
            raise ValueError("each case needs a ticket, repeat, clean start pin, workload and verification plan")
    trials = {}
    identities = set()
    for case in cases:
        identity = (case["ticket"], case["repeat"])
        labels = obj(case.get("trials"))
        if identity in identities or set(labels) != set(ARMS):
            raise ValueError(f"duplicate case or incomplete trial plan for {identity}")
        identities.add(identity)
        for arm, label in labels.items():
            if not text(label) or label in trials:
                raise ValueError(f"invalid or repeated trial label for {identity}")
            trials[label] = (case, arm, False)
    for case in controls:
        label, arm = case.get("trial"), case.get("arm")
        if not text(label) or label in trials or arm not in ARMS:
            raise ValueError("each control needs a unique trial label and a named arm")
        trials[label] = (case, arm, True)
    return trials


def run_ids(row):
    return {agent["rid"] for agent in objects(row.get("agents")) if text(agent.get("rid"))}


def roles(row, arm, runner, rounds, delivered, issues):
    calls, agents, sources = (objects(row.get(key)) for key in ("role_calls", "agents", "result_provenance"))
    if any(not isinstance(row.get(key), list) or len(parsed) != len(row[key])
           for key, parsed in (("role_calls", calls), ("agents", agents), ("result_provenance", sources))):
        issues.append("native role calls, transcripts or result provenance missing/invalid")
    expected = {"research": ("researcher", runner["researcher"])}
    for role, stem, total, model in (
        ("builder", "build", rounds["build"], runner["retry_builder"]),
        ("reviewer", "review", rounds["review"], runner["reviewer"]),
    ):
        if (total or 0) > len(calls):
            issues.append(f"{stem} rounds exceed recorded role calls")
        for n in range(1, min(total or 0, len(calls)) + 1):
            expected[f"{stem}-{n}"] = (role, model)

    observed, latest, spawns = {}, {}, set()
    keys = set()
    for call in sorted(calls, key=lambda call: call["spawn"] if count(call.get("spawn")) else 0):
        stem, spawn = call.get("stem"), call.get("spawn")
        if not text(stem) or not count(spawn) or not spawn or spawn in spawns:
            issues.append("invalid or repeated role call identity")
            continue
        spawns.add(spawn)
        keys.add((stem, spawn))
        if stem not in expected:
            issues.append(f"unexpected role call {stem}")
            continue
        role, alias = expected[stem]
        if stem == "build-1" and stem not in latest:
            alias = arm["first_builder"]
        latest[stem] = spawn
        role = f"factory:{role}"
        matching = [agent for agent in agents if agent.get("stem") == stem and agent.get("spawn") == spawn]
        agent = matching[0] if len(matching) == 1 else {}
        observed[f"{stem}@{spawn}"] = agent.get("provider_models")
        if (call.get("role") != role or call.get("requested_model") != alias or agent.get("role") != role
                or agent.get("sent_model") != alias or agent.get("meta_model") != alias
                or agent.get("provider_models") != [runner["models"][alias]] or not text(agent.get("rid"))):
            issues.append(f"effective model or transcript missing/mismatched for {stem}@{spawn}")

    if len(run_ids(row)) > 1 or any(
        not text(agent.get("stem")) or not count(agent.get("spawn")) or (agent["stem"], agent["spawn"]) not in keys
        for agent in agents
    ):
        issues.append("transcripts do not identify a single run and its role calls")
    if (delivered or rounds["build"] or rounds["review"]) and expected.keys() - latest.keys():
        issues.append("one or more recorded rounds lack role calls")
    if delivered:
        verdicts = obj(row.get("recorded_verdicts"))
        for stem, verdict in (("research", "READY"), (f"build-{rounds['build']}", "DONE"),
                              (f"review-{rounds['review']}", "PASS")):
            spawn = latest.get(stem)
            matching = [source for source in sources if source.get("stem") == stem
                        and count(source.get("spawn")) and source["spawn"] == spawn]
            if (spawn is None or verdicts.get(f"{stem}@{spawn}") != verdict or len(matching) != 1
                    or matching[0].get("via") != "hook" or matching[0].get("has_transcript_path") is not True):
                issues.append(f"missing or inconsistent native {stem} result ({verdict})")
    return observed, len(keys) > len(latest)


def delivery(row, case, rounds, issues):
    failures = []
    head = row.get("head")
    gates = objects(row.get("gates"))
    gate_rounds = [gate.get("round") for gate in gates]
    latest = [gate for gate in gates if gate.get("round") == rounds["build"]]
    gate = latest[0] if len(latest) == 1 else {}
    results = objects(gate.get("results"))
    ids = [result.get("id") for result in results]
    if not sha(head) or row.get("reviewed_head") != head or gate.get("head") != head:
        issues.append("tested, reviewed and delivered HEAD must match")
    if (len(gates) != rounds["build"] or not all(count(n) for n in gate_rounds)
            or sorted(gate_rounds) != list(range(1, len(gates) + 1))
            or any(type(gate.get("ok")) is not bool for gate in gates)
            or sum(gate["ok"] is False for gate in gates) != rounds["gate_fail"]):
        issues.append("gate evidence does not match the recorded rounds")
    if not all(text(gate_id) for gate_id in ids) or sorted(ids) != sorted(case["required_gates"]):
        issues.append("final gate IDs do not match the verification plan")
    if gate.get("ok") is not True or any(
        result.get("status") != "pass" or not count(result.get("exit")) or result["exit"] != 0 for result in results
    ):
        failures.append("final gates did not all pass")
    proof = next((result.get("proof") for result in results if result.get("id") == "runtime"), None)
    if not text(proof) or row.get("runtime_proof") != proof:
        issues.append("runtime proof missing or does not match the final gate")
    for key, expected in (("draft", True), ("draft_linked", True), ("review_in_draft", True), ("source_dirty", False)):
        if type(row.get(key)) is not bool:
            issues.append(f"{key} missing/invalid")
        elif row[key] is not expected:
            failures.append(f"{key}={row[key]}")
    feature = obj(row.get("feature"))
    if feature.get("gate") != "passed at delivery" or feature.get("delivery") != "reviewed commits present":
        issues.append("feature-evidence does not corroborate current delivery")
    heldout = obj(row.get("heldout_at_head"))
    # shortcut: the legacy export uses the manifest attestation for the held-out HEAD. New exports can bind it explicitly.
    if "head" in heldout and heldout["head"] != head:
        issues.append("held-out check ran on the wrong HEAD")
    passed, exit_code = heldout.get("pass"), heldout.get("exit")
    if type(passed) is not bool or type(exit_code) is not int or passed != (exit_code == 0):
        issues.append("held-out check missing/inconsistent")
    elif not passed:
        failures.append("held-out behavior failed")
    return failures, gate.get("head")


def attempt(row, case, arm, runner, reused):
    issues = []
    session = obj(row.get("session"))
    for key in ("ticket", "starting_revision", "difficulty"):
        if row.get(key) != case[key]:
            issues.append(f"{key} missing/mismatched")
    for key in ("repeat", "starting_clean", "workload", "heldout_check", "required_gates"):
        if key in row and (type(row[key]) is not type(case[key]) or row[key] != case[key]):
            issues.append(f"{key} contradicts manifest")
    stamp = row.get("factory_revision")
    if not text(stamp) or len(stamp) < 7 or not arm["factory_revision"].startswith(stamp):
        issues.append("Factory revision missing/mismatched")
    cap = session.get("provider_cap_usd")
    if (arm["runner"] != runner["id"] or row.get("runner", runner["id"]) != runner["id"]
            or not number(cap) or cap != runner["provider_cap_usd"]
            or session.get("timeout_seconds", runner["timeout_seconds"]) != runner["timeout_seconds"]):
        issues.append("runner or session limits missing/mismatched")
    if row.get("profile_enabled") is not arm["profile_enabled"] or session.get("session_label") != row["trial"]:
        issues.append("profile flag or session identity missing/mismatched")
    if any(row.get(key) is not True for key in ("native_plugin_loaded", "slash_command_listed", "scoped_skill_transcript")):
        issues.append("effective native runner missing/unconfirmed")
    if reused.intersection(run_ids(row)):
        issues.append("transcript run ID reused across input rows")

    exit_code, status, outcome = session.get("exit"), row.get("status"), row.get("outcome")
    launch = row.get("launch_result")
    if exit_code == "timed-out":
        state = "timed-out"
    elif outcome in BLOCKED or status in BLOCKED:
        state = "blocked"
    elif outcome in ("failed", "interrupted") or (
        type(exit_code) is int and (exit_code != 0 or (text(launch) and launch != "success"))
    ):
        state = "failed"
    elif type(exit_code) is int and exit_code == 0 and launch == "success" and outcome == "delivered":
        state = "delivered"
    else:
        state = "unknown"
        issues.append("terminal outcome or launcher result missing/inconsistent")
    if state != "timed-out" and type(exit_code) is not int:
        issues.append("launcher exit missing/invalid")
    if state in ("delivered", "blocked") and (outcome != row.get("stage") or launch != "success" or exit_code != 0):
        issues.append("Factory terminal state and launcher disagree")
    if state != "delivered" and (outcome == "delivered" or status == "ready-for-review"):
        issues.append("launcher did not complete a claimed delivery")

    raw_rounds = obj(row.get("rounds"))
    rounds = {key: raw_rounds.get(key) if count(raw_rounds.get(key)) else None
              for key in ("build", "review", "gate_fail")}
    if None in rounds.values() or (state == "delivered" and (not rounds["build"] or not rounds["review"])):
        issues.append("round counters missing/invalid")
    elif max(rounds["review"], rounds["gate_fail"]) > rounds["build"]:
        issues.append("round counters inconsistent")

    models, respawn = roles(row, arm, runner, rounds, state == "delivered", issues)
    retry = respawn or any((rounds[key] or 0) > 1 for key in ("build", "review"))
    if not retry and (None in rounds.values() or not isinstance(row.get("role_calls"), list)):
        retry = None
    failures, tested = [], None
    if state == "delivered":
        if status != "ready-for-review":
            issues.append("delivered ticket status is not ready-for-review")
        failures, tested = delivery(row, case, rounds, issues)
    reported = row.get("correct_delivery")
    if reported is not None and (type(reported) is not bool or
                                 (not issues and reported != (state == "delivered" and not failures))):
        issues.append("reported delivery verdict contradicts the evidence")

    cost, seconds, usage = row.get("estimated_cost_usd"), session.get("seconds"), row.get("model_usage")
    cost_issue = None
    if not number(cost):
        cost_issue = "list estimate missing/invalid"
    elif state == "delivered" and not obj(usage):
        cost_issue = "no per-model list-cost evidence for delivery"
    elif obj(usage):
        model_costs = [obj(entry).get("costUSD") for entry in usage.values()]
        if (any(obj(entry).get("costBasis") != "list" for entry in usage.values())
                or not all(number(value) for value in model_costs)
                or not math.isclose(math.fsum(model_costs), cost, abs_tol=0.00001)):
            cost_issue = "launch estimate and per-model list-cost evidence disagree"
    correct = state == "delivered" and not (issues or failures)
    return {
        "trial": row["trial"], "state": state, "factory_status": status, "factory_outcome": outcome,
        "factory_stamp": stamp, "profile_enabled": row.get("profile_enabled"),
        "starting_revision": row.get("starting_revision"), "launcher_exit": exit_code,
        "rounds": rounds, "retry": retry, "effective_models": models,
        "issues": issues, "delivery_failures": failures, "correct_delivery": correct,
        "first_pass": correct and retry is False, "head": row.get("head"), "tested_head": tested,
        "reviewed_head": row.get("reviewed_head"), "heldout_result": row.get("heldout_at_head"),
        "seconds": seconds if number(seconds) else None,
        "estimated_list_cost_usd": cost if not cost_issue else None, "list_cost_issue": cost_issue,
        "reported_model_usage": usage,
    }


def summarize(attempts, eligible):
    total = len(attempts)
    correct = sum(run["correct_delivery"] for run in attempts)
    first_pass = sum(run["first_pass"] for run in attempts)
    retries = sum(run["retry"] is True for run in attempts)
    unknown_retry = sum(run["retry"] is None for run in attempts)
    states = Counter(run["state"] for run in attempts)
    times = [run["seconds"] for run in attempts if run["seconds"] is not None]
    costs = [run["estimated_list_cost_usd"] for run in attempts if run["estimated_list_cost_usd"] is not None]
    cost = math.fsum(costs)
    return {
        "attempts": total, "correct": correct, "eligible_correct": eligible, "first_pass": first_pass,
        "correct_rate": correct / total if total else None, "first_pass_rate": first_pass / total if total else None,
        "retries": retries, "unknown_retry": unknown_retry,
        "retry_rate": retries / total if total and not unknown_retry else None,
        "states": {state: states[state] for state in STATES},
        "blocked_rate": states["blocked"] / total if total and not states["unknown"] else None,
        "missing_wall_time": total - len(times), "missing_list_cost": total - len(costs),
        "median_wall_seconds": median(times) if total and len(times) == total else None,
        "known_list_cost_usd": cost,
        "estimated_list_cost_per_correct_usd": cost / correct if eligible and len(costs) == total else None,
    }


def benchmark(plan, matched, controlled):
    trials = validate_plan(plan)
    arms, runner = plan["arms"], plan["runner"]
    sources = (matched, controlled)
    counts = Counter(rid for rows in sources for row in rows for rid in run_ids(row))
    reused = {rid for rid, n in counts.items() if n > 1}
    by_trial, unmatched, unplanned_controls = defaultdict(list), [], []
    issues = []
    if any(arm["runner"] != runner["id"] for arm in arms.values()):
        issues.append("arms do not declare the same effective runner")
    for control_input, rows in enumerate(sources):
        for row in rows:
            label = row.get("trial")
            if not text(label) or label not in trials:
                target = unplanned_controls if control_input else unmatched
                target.append(label)
                continue
            case, arm, is_control = trials[label]
            if control_input and not is_control:
                issues.append(f"{label}: ordinary trial found in control input")
                unplanned_controls.append(label)
                continue
            if is_control and not control_input:
                issues.append(f"{label}: mechanism trial found in matched input")
            by_trial[label].append(attempt(row, case, arms[arm], runner, reused))
    if unmatched:
        issues.append(f"{len(unmatched)} matched-input rows have no planned trial")
    for runs in by_trial.values():
        if len(runs) > 1:
            for run in runs:
                run["issues"].append("duplicate planned trial")
                run["correct_delivery"] = run["first_pass"] = False

    pairs, losses, eligible = [], [], Counter()
    by_arm = defaultdict(list)
    for case in plan["cases"]:
        results = {arm: by_trial[case["trials"][arm]] for arm in ARMS}
        pair_issues = []
        for arm, runs in results.items():
            by_arm[arm].extend(runs)
            if len(runs) != 1:
                pair_issues.append(f"{arm}: expected one {case['trials'][arm]} row, found {len(runs)}")
            pair_issues.extend(f"{arm}: {issue}" for run in runs for issue in run["issues"])
        if not pair_issues:
            correct = {arm: results[arm][0]["correct_delivery"] for arm in ARMS}
            eligible.update(correct)
            if correct["baseline"] and not correct["candidate"]:
                losses.append({"fixture": case["ticket"], "repeat": case["repeat"]})
        pairs.append({"fixture": case["ticket"], "repeat": case["repeat"], "plan": case,
                      "arms": results, "issues": pair_issues})

    summaries = {arm: summarize(by_arm[arm], eligible[arm]) for arm in ARMS}
    for arm, summary in summaries.items():
        if not summary["eligible_correct"]:
            issues.append(f"{arm}: zero eligible correct deliveries")
        if summary["missing_list_cost"] or summary["missing_wall_time"] or summary["unknown_retry"]:
            issues.append(f"{arm}: missing cost, time or retry data (see counts)")
    if any(pair["issues"] for pair in pairs):
        issues.append("one or more pairs are missing, mismatched or have invalid evidence")
    estimates = None
    if not issues and not losses:
        estimates = {}
        for key in ("median_wall_seconds", "estimated_list_cost_per_correct_usd"):
            baseline, candidate = (summaries[arm][key] for arm in ARMS)
            estimates[key] = {"difference": candidate - baseline,
                              "relative_change": (candidate - baseline) / baseline if baseline else None}
    controls = []
    for case in plan.get("controls", []):
        runs = by_trial[case["trial"]]
        controls.append({"plan": case, "attempts": runs,
                         "issues": [] if len(runs) == 1 else [f"expected one control row, found {len(runs)}"]})
    return {
        "treatment": plan["treatment"], "attestation": plan["attestation"],
        "factory_checkout_baseline": plan.get("factory_checkout_baseline"), "arms": arms, "runner": runner,
        "planned_pairs": len(pairs),
        "complete_pairs": sum(all(len(runs) == 1 for runs in pair["arms"].values()) for pair in pairs),
        "comparable_pairs": sum(not pair["issues"] for pair in pairs),
        "ordinary_attempts": sum(len(runs) for runs in by_arm.values()),
        "unassigned_matched_trials": unmatched, "unassigned_control_trials": unplanned_controls,
        "pairs": pairs, "summaries": summaries, "controlled_mechanism_evidence": controls,
        "comparison": "quality regression observed" if losses else "inconclusive" if issues else "descriptive",
        "quality_losses": losses, "comparison_issues": issues, "descriptive_changes": estimates,
    }


def compare(manifest, matched, controlled):
    try:
        plan = read_json(manifest)
        if not isinstance(plan, dict):
            raise ValueError("expected a manifest JSON object")
        result = benchmark(plan, read_rows(matched), read_rows(controlled))
        return json.dumps(result, indent=2, allow_nan=False), 0 if result["comparison"] == "descriptive" else 1
    except (OSError, ValueError, OverflowError) as error:
        raise FactoryError(f"benchmark: {error}") from error
