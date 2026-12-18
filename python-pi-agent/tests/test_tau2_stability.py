"""Offline contracts for the five frozen retail rounds. No model clients."""
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation"))
import retail_stability as study  # noqa: E402
import retail_report as report  # noqa: E402


def pair(task, a, b, fork=True, rejects=0):
    trial = dict(task_id=str(task), trial_index=1, fork_digest="abc" if fork else None,
                 write_calls=int(fork), grading_error=None, verifier_rejections=0,
                 conservative_cost=0.2, cache_aware_cost=0.1, resolved=a, arm="t0_single",
                 shared_conservative_cost=0.0, shared_cache_aware_cost=0.0)
    return {"t0": trial, "t1": dict(trial, arm="t1_structured_prewrite", resolved=b,
                                   verifier_rejections=rejects,
                                   shared_conservative_cost=0.1 if fork else 0.2,
                                   shared_cache_aware_cost=0.05 if fork else 0.1)}


def save(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")


class StabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest = study.reference()
        pinned = patch.object(study, "pinned", side_effect=study.reference)
        pinned.start()
        self.addCleanup(pinned.stop)
        self.gold = {"task_count": 114, "gold_write_error_tasks": []}

    def fake_runner(self, directory, *, budget=None, resume=False):
        directory.mkdir(exist_ok=True)
        save(directory / "gold_preflight.json", self.gold)
        if budget is None:
            save(directory / "manifest.json", self.manifest)
            return
        self.budgets.append(budget)
        rows = [pair(i, True, True, False) for i in range(114)]
        self.finish(directory, rows)

    def finish(self, directory, rows):
        (directory / "trials.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        save(directory / "results.json", dict(
            paired_trials_completed=len(rows), errors_count=0, stop_reason=None,
            t0_trials=[r["t0"] for r in rows], t1_trials=[r["t1"] for r in rows],
            completed_pairs_conservative_cny=22.8, completed_pairs_cache_aware_cny=11.4,
            total_conservative_cny=23, total_cache_aware_cny=12))

    def test_default_offline_and_wrong_manifest_blocks_launch(self):
        self.budgets = []
        with patch.object(study, "invoke", self.fake_runner):
            study.main(["--out", str(self.root)])
            self.manifest["k"] = 5
            with self.assertRaisesRegex(ValueError, "k"):
                study.main(["--out", str(self.root), "--run", "--budget-cny", "140"])
        self.assertEqual(self.budgets, [])

    def test_shared_budget_and_explicit_resume(self):
        self.budgets = []
        args = ["--out", str(self.root)]
        with patch.object(study, "invoke", self.fake_runner):
            with self.assertRaises(SystemExit):
                study.main(args + ["--run", "--budget-cny", "45"])
            self.assertEqual(self.budgets, [45, 22])
            with self.assertRaises(ValueError):
                study.main(args + ["--resume", "--remaining-cny", "45"])

    def test_five_rounds_and_no_double_launch(self):
        self.budgets = []
        args = ["--out", str(self.root), "--run", "--budget-cny", "140"]
        with patch.object(study, "invoke", self.fake_runner):
            study.main(args)
            with self.assertRaises(ValueError):
                study.main(args)
        self.assertEqual(self.budgets, [140, 117, 94, 71, 48])
        content = (self.root / "STABILITY.zh.md").read_text(encoding="utf-8")
        self.assertIn("570/570", content)
        self.assertIn("114/114", content)
        self.assertIn("57.0000", content)
        self.assertIn("60.0000", content)

    def test_pair_integrity(self):
        row = pair(9, True, False)
        with self.assertRaises(ValueError):
            report.validate([row, row])
        row["t1"]["fork_digest"] = "other"
        with self.assertRaises(ValueError):
            report.validate([row])
        with self.assertRaises(ValueError):
            report.validate([pair(0, False, True, False)])

    def test_interrupt_after_resume_uses_newer_log(self):
        self.budgets = []
        args = ["--out", str(self.root)]
        directory = self.root / "round-1"

        def interrupted(folder, *, budget=None, resume=False):
            if budget is None:
                self.fake_runner(folder)
                return
            (folder / "launches.jsonl").touch()
            self.finish(folder, [pair(1, True, True, False)])
            with (folder / "trials.jsonl").open("a") as f:
                f.write(json.dumps(pair(0, True, True, False)) + "\n")
            raise KeyboardInterrupt

        with patch.object(study, "invoke", interrupted), self.assertRaises(KeyboardInterrupt):
            study.main(args + ["--run", "--budget-cny", "140"])
        self.assertIn("2/570", (self.root / "STABILITY.zh.md").read_text(encoding="utf-8"))
        with patch.object(study, "invoke", wraps=self.fake_runner) as runner:
            study.main(args + ["--resume", "--remaining-cny", "130"])
        runner.assert_any_call(directory, budget=130, resume=True)
        self.assertEqual(self.budgets, [130, 107, 84, 61, 38])

    def test_review_preserves_early_rejections_and_local_labels(self):
        directory = self.root / "round-1"
        directory.mkdir()
        row = pair(2, False, True, rejects=2)
        self.finish(directory, [row])
        save(directory / "manifest.json", self.manifest)
        save(directory / "gold_preflight.json", self.gold)
        for arm in ("t0", "t1"):
            trace = directory / "traces/task-002/trial-001" / arm
            trace.mkdir(parents=True)
            (trace / "agent.jsonl").write_text("private", encoding="utf-8")
            events = [dict(kind="prewrite_verdict", decision=d, reason="private")
                      for d in ("BLOCK", "INCONCLUSIVE", "ALLOW")] if arm == "t1" else []
            save(trace / "timeline.json", dict(result=row[arm], events=events))
        study.main(["--out", str(self.root), "--report"])
        sheet = self.root / "review.csv"
        with sheet.open(encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual([r["decision"] for r in rows], ["PAIR", "BLOCK", "INCONCLUSIVE"])
        rows[1]["label"] = "误拦"
        with sheet.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        study.main(["--out", str(self.root), "--report"])
        content = (self.root / "STABILITY.zh.md").read_text(encoding="utf-8")
        self.assertIn("1/570", content)
        self.assertIn("误拦 1", content)
        self.assertNotIn("private", content)
        self.assertIn("误拦", sheet.read_text(encoding="utf-8"))

    def test_ambiguous_pair_does_not_count_as_ambiguous_verdict(self):
        rows = [dict(id="R1-T001", decision="PAIR", outcome="胜", sequence="ALLOW")]
        sheet = self.root / "labels.csv"
        report.review(sheet, rows)
        sheet.write_text(sheet.read_text(encoding="utf-8-sig").rstrip() + "证据不足\n",
                         encoding="utf-8-sig")
        counts = report.review(sheet, rows)
        self.assertEqual(sum(counts[key] for key in report.PAIR_LABELS), 1)
        self.assertEqual(sum(counts[key] for key in report.EVENT_LABELS), 0)
