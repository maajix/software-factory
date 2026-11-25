"""Exercise the read-only evaluator through the installed Factory entry point."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin" / "factory"
START, HEAD, FACTORY = "1" * 40, "2" * 40, "3" * 40


def delivered(label, enabled, *, retry=False):
    rounds = 2 if retry else 1
    route = [("research", "researcher", "large"), ("build-1", "builder", "small" if enabled else "standard")]
    if retry:
        route.append(("build-2", "builder", "standard"))
    route.append(("review-1", "reviewer", "standard"))
    calls, agents, sources, verdicts = [], [], [], {}
    for spawn, (stem, role, model) in enumerate(route, 1):
        call = {"stem": stem, "spawn": spawn, "role": f"factory:{role}"}
        calls.append(dict(call, requested_model=model))
        agents.append(dict(call, rid=label, sent_model=model, meta_model=model, provider_models=[f"fixture-{model}"]))
        sources.append(dict(call, via="hook", has_transcript_path=True))
        verdicts[f"{stem}@{spawn}"] = {"researcher": "READY", "builder": "DONE", "reviewer": "PASS"}[role]
    cost = 0.25 if enabled else 0.5
    proof = "Acceptance check passed through the fixture CLI."
    return {
        "trial": label, "ticket": "fixture", "profile_enabled": enabled, "factory_revision": FACTORY[:7],
        "starting_revision": START, "difficulty": "simple", "session": {
            "session_label": label, "exit": 0, "seconds": 10 if enabled else 20, "provider_cap_usd": 1.0,
        },
        "native_plugin_loaded": True, "slash_command_listed": True, "scoped_skill_transcript": True,
        "launch_result": "success", "stage": "delivered", "outcome": "delivered", "status": "ready-for-review",
        "rounds": {"build": rounds, "review": 1, "gate_fail": int(retry)},
        "role_calls": calls, "agents": agents, "result_provenance": sources, "recorded_verdicts": verdicts,
        "gates": ([{"round": 1, "ok": False, "head": START, "results": []}] if retry else []) + [{
            "round": rounds, "ok": True, "head": HEAD,
            "results": [{"id": "runtime", "status": "pass", "exit": 0, "proof": proof}],
        }],
        "feature": {"gate": "passed at delivery", "delivery": "reviewed commits present"},
        "head": HEAD, "reviewed_head": HEAD, "source_dirty": False, "runtime_proof": proof,
        "draft": True, "draft_linked": True, "review_in_draft": True,
        "heldout_at_head": {"head": HEAD, "pass": True, "exit": 0},
        "estimated_cost_usd": cost, "model_usage": {"fixture-standard": {"costUSD": cost, "costBasis": "list"}},
    }


class EvalCompare(unittest.TestCase):
    def setUp(self):
        self.case = {
            "ticket": "fixture", "repeat": 1, "starting_revision": START, "starting_clean": True,
            "difficulty": "simple", "workload": "synthetic fixture", "required_gates": ["runtime"],
            "heldout_check": "independent fixture check",
        }
        self.plan = {
            "treatment": "synthetic routing change", "attestation": "synthetic frozen fixture and runner",
            "runner": {
                "id": "fixture-runner", "provider_cap_usd": 1, "timeout_seconds": 120,
                "models": {role: f"fixture-{role}" for role in ("large", "standard", "small")},
                "researcher": "large", "retry_builder": "standard", "reviewer": "standard",
            },
            "arms": {
                "baseline": {"profile_enabled": False, "first_builder": "standard", "runner": "fixture-runner",
                             "factory_revision": FACTORY},
                "candidate": {"profile_enabled": True, "first_builder": "small", "runner": "fixture-runner",
                              "factory_revision": FACTORY},
            },
            "cases": [dict(self.case, trials={"baseline": "a", "candidate": "b"})],
        }
        self.rows = [delivered("a", False), delivered("b", True)]

    def compare(self, status, *, rows=None, controls=()):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch)
            inputs = {"manifest.json": json.dumps(self.plan),
                      "matched.jsonl": "\n".join(map(json.dumps, self.rows if rows is None else rows)),
                      "controlled.jsonl": "\n".join(map(json.dumps, controls))}
            for name, content in inputs.items():
                (path / name).write_text(content)
            command = [sys.executable, "-B", str(BIN), "eval", "compare", "manifest.json", "matched.jsonl",
                       "--controlled", "controlled.jsonl"]
            result = subprocess.run(command, cwd=path, capture_output=True, text=True)
            self.assertEqual(result.returncode, status, result.stderr or result.stdout)
            self.assertEqual({entry.name: entry.read_text() for entry in path.iterdir()}, inputs)
            if status == 2:
                self.assertFalse(result.stdout)
                self.assertIn("factory:", result.stderr)
                return result.stderr
            return json.loads(result.stdout)

    def test_compare_uses_paired_rows_and_keeps_control_separate(self):
        self.plan["controls"] = [dict(self.case, trial="control", arm="candidate")]
        report = self.compare(0, rows=self.rows[::-1], controls=[delivered("control", True, retry=True)])
        self.assertEqual(report["ordinary_attempts"], 2)
        self.assertEqual(report["comparable_pairs"], 1)
        pair, = report["pairs"]
        self.assertEqual(pair["arms"]["candidate"][0]["starting_revision"], START)
        self.assertEqual(report["summaries"]["candidate"]["first_pass"], 1)
        self.assertEqual(report["descriptive_changes"]["estimated_list_cost_per_correct_usd"]["relative_change"], -0.5)
        control = report["controlled_mechanism_evidence"][0]["attempts"][0]
        self.assertTrue(control["retry"])
        self.assertTrue(control["correct_delivery"])
        self.assertEqual(control["effective_models"]["build-2@3"], ["fixture-standard"])

    def test_missing_and_wrong_head_evidence_withhold_deltas(self):
        missing = self.compare(1, rows=self.rows[:1])
        self.assertEqual(missing["pairs"][0]["arms"]["candidate"], [])
        self.assertIsNone(missing["descriptive_changes"])
        for proof in ("reviewed_head", "gates", "heldout_at_head"):
            with self.subTest(proof=proof):
                rows = copy.deepcopy(self.rows)
                candidate = rows[1]
                if proof == "gates":
                    candidate[proof][0]["head"] = START
                elif proof == "heldout_at_head":
                    candidate[proof]["head"] = START
                else:
                    candidate[proof] = START
                report = self.compare(1, rows=rows)
                trial = report["pairs"][0]["arms"]["candidate"][0]
                self.assertFalse(trial["correct_delivery"])
                self.assertTrue(any("HEAD" in issue for issue in trial["issues"]))
                self.assertIsNone(report["descriptive_changes"])

    def test_quality_regression_is_visible_even_with_zero_correct_candidate_deliveries(self):
        self.rows[1]["heldout_at_head"].update({"pass": False, "exit": 1})
        report = self.compare(1)
        self.assertEqual(report["comparison"], "quality regression observed")
        self.assertEqual(report["quality_losses"], [{"fixture": "fixture", "repeat": 1}])
        self.assertEqual(report["summaries"]["candidate"]["correct"], 0)
        self.assertIsNone(report["summaries"]["candidate"]["estimated_list_cost_per_correct_usd"])
        self.assertIsNone(report["descriptive_changes"])

    def test_unsuccessful_attempts_still_cost_time_and_money(self):
        for repeat, (state, exit_code, seconds) in enumerate(
            (("failed", 1, 40), ("needs-human", 0, 80), (None, "timed-out", 120)), start=2
        ):
            baseline, candidate = f"a-{repeat}", f"b-{repeat}"
            self.plan["cases"].append(dict(self.case, repeat=repeat, trials={"baseline": baseline, "candidate": candidate}))
            self.rows.append(delivered(baseline, False))
            row = delivered(candidate, True)
            row.update(stage=state, outcome=state, status=state or "claimed", estimated_cost_usd=0.125,
                       model_usage={}, rounds={"build": 0, "review": 0, "gate_fail": 0},
                       role_calls=[], agents=[], result_provenance=[])
            row["session"].update(exit=exit_code, seconds=seconds)
            self.rows.append(row)
        summary = self.compare(1)["summaries"]["candidate"]
        self.assertEqual(summary["states"], {"delivered": 1, "blocked": 1, "failed": 1, "timed-out": 1, "unknown": 0})
        self.assertEqual(summary["median_wall_seconds"], 60)
        self.assertEqual(summary["estimated_list_cost_per_correct_usd"], 0.625)
        del self.rows[-1]["estimated_cost_usd"]
        summary = self.compare(1)["summaries"]["candidate"]
        self.assertEqual(summary["missing_list_cost"], 1)
        self.assertIsNone(summary["estimated_list_cost_per_correct_usd"])

    def test_invalid_manifest_explains_missing_role_mapping(self):
        del self.plan["runner"]["models"]["small"]
        self.assertIn("effective provider model ID", self.compare(2))
