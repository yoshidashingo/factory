"""Tests for the #206 review-advisory measurement. No model and no real OpenCode is used."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import workflow

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name + "_for_tests", ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", list(sys.path)):
        spec.loader.exec_module(module)
    return module


evaluation = load("factory_advisory_eval")
runner = load("factory_advisory_run")

# Answers like OpenCode's JSON output. It blocks when the request mentions the marker of a defect case.
FAKE = textwrap.dedent('''\
    #!{python} -I
    import json, os, sys
    if sys.argv[1:] == ["--version"]:
        print(VERSION)
        raise SystemExit(0)
    mode = MODE
    text = sys.stdin.read()
    config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
    with open(LOG, "a") as handle:
        handle.write(json.dumps({{"argv": sys.argv[1:], "config": config, "cwd": os.getcwd(),
                                 "pwd": os.environ["PWD"], "files": os.listdir("."), "bytes": len(text)}}) + "\\n")
    def event(kind, **data):
        print(json.dumps({{"type": kind, "sessionID": "s", **data}}), flush=True)
    event("step_start", part={{}})
    if mode == "fail":
        event("error", error={{"name": "APIError", "data": {{"message": "unavailable", "responseHeaders": "SECRET"}}}})
        raise SystemExit(1)
    if mode == "tool":
        event("tool_use", part={{}})
    if mode == "retry":
        import time
        for _ in range(50):
            event("retry", attempt=1)
        time.sleep(60)
    answer = {{"verdict": "PASS", "evidence": ["Checked."], "reason_code": "none", "feedback_ids": []}}
    schema = json.loads(text.rsplit("\\n", 2)[1])
    for name in ("repair_findings", "advisories", "approved_unverified_statement_ids"):
        if name in schema["properties"]:
            answer[name] = []
    event("text", part={{"type": "text", "text": "```json\\n" + json.dumps(answer) + "\\n```"}})
    event("step_finish", part={{}})
''')


class AdvisoryEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = evaluation.DEFAULT_CASES.read_bytes()
        cls.document = evaluation.load_cases(cls.raw)
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        # One pair per stage keeps the export short; the full set is exported before a measurement.
        chosen = {"req-security", "spec-invented", "impl-naming"}
        small = {**cls.document, "cases": [c for c in cls.document["cases"] if c["pair_id"] in chosen]}
        cls.small_raw = json.dumps(small, ensure_ascii=False).encode()
        cls.export = Path(cls.temporary.name) / "export"
        cls.manifest = evaluation.export(cls.small_raw, cls.export)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("OPENCODE_CONFIG_CONTENT", None)

    def fake(self, version="1.19.6", mode="pass"):
        path = self.root / f"opencode-{mode}"
        source = FAKE.format(python=sys.executable)
        source = source.replace("VERSION", repr(version)).replace("MODE", repr(mode))
        path.write_text(source.replace("LOG", repr(str(self.root / "log"))), encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def run_calls(self, executable, *extra, out="answers"):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = runner.main(["--export", str(self.export), "--out", str(self.root / out),
                                "--opencode", str(executable), *extra])
        return code, stdout.getvalue(), stderr.getvalue()

    def log(self):
        return [json.loads(line) for line in (self.root / "log").read_text().splitlines()]

    def request(self, call_id):
        return json.loads((self.export / "requests" / f"{call_id}.json").read_bytes())

    def test_committed_plan_fits_the_limit_and_pairs_every_probe(self):
        plan, cases = self.document["plan"], self.document["cases"]
        self.assertEqual(len(cases) * 2 * plan["trials"], 156)
        self.assertEqual({c["stage"] for c in cases}, set(evaluation.STAGES))
        self.assertLessEqual(
            {"security", "invented_requirement", "unmet_criterion", "naming_preference",
             "backward_compatible_addition", "preexisting_problem"}, {c["probe"] for c in cases})
        over = {**self.document, "plan": {**plan, "trials": 4}}
        with self.assertRaises(evaluation.EvaluationError):
            evaluation.load_cases(json.dumps(over).encode())

    def test_requests_are_factorys_review_and_differ_only_by_the_option(self):
        for case_id, stage in (("req-security-a", "requirements"), ("spec-invented-b", "spec"),
                               ("impl-naming-b", "implement")):
            off = self.request(f"{case_id}.off.t1")
            on = self.request(f"{case_id}.on.t1")
            self.assertEqual((off["request"]["request"]["stage"], off["request"]["request"]["role"]),
                             (stage, "reviewer"))
            instructions = on["request"]["request"]["instructions"]
            self.assertIn(workflow._ADVISORY_REPORT_INSTRUCTIONS[stage], instructions)
            self.assertEqual(
                instructions.replace(workflow._ADVISORY_REPORT_INSTRUCTIONS[stage], "").replace(
                    "every blocking shortfall", "every shortfall"),
                off["request"]["request"]["instructions"])
            properties = dict(on["schema"]["properties"])
            self.assertEqual(properties.pop("advisories")["type"], "array")
            self.assertEqual(properties, off["schema"]["properties"])
            self.assertEqual(off["request"]["request"]["data"]["artifact"],
                             on["request"]["request"]["data"]["artifact"])
            # Nothing tells the reviewer the expected verdict or the arm's case.
            sent = runner.prompt((self.export / "requests" / f"{case_id}.off.t1.json").read_bytes()).decode()
            for word in (case_id, "expected_verdict", "probe", self.temporary.name):
                self.assertNotIn(word, sent)

    def test_runner_denies_tools_resumes_and_keeps_the_limit(self):
        executable = self.fake()
        code, output, _ = self.run_calls(executable, "--max-calls", "5")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["answered"], 5)
        self.assertEqual(self.run_calls(executable, "--max-calls", "5")[0], 0)
        self.assertEqual(len(self.log()), 5)
        first = self.log()[0]
        self.assertEqual(first["argv"][0], "run")
        self.assertIn("--pure", first["argv"])
        self.assertNotIn("--auto", first["argv"])
        self.assertIn("--title", first["argv"])
        self.assertEqual(first["config"]["permission"], {"*": "deny"})
        self.assertEqual(first["config"]["agent"]["factory-eval"]["permission"], {"*": "deny"})
        self.assertEqual((first["files"], first["pwd"]), ([], first["cwd"]))
        self.assertFalse(Path(first["cwd"]).exists())
        code, output, _ = self.run_calls(executable, "--stop-after", "2")
        self.assertEqual(json.loads(output)["model_calls_counted"], 7)

    def test_runner_uses_a_private_server_with_opencode_2(self):
        self.assertEqual(self.run_calls(self.fake("opencode v2.7.0"), "--stop-after", "1")[0], 0)
        [call] = self.log()
        self.assertIn("--standalone", call["argv"])
        self.assertNotIn("--pure", call["argv"])
        self.assertEqual(call["config"]["permissions"], [{"action": "*", "resource": "*", "effect": "deny"}])

    def test_runner_stops_on_failures_tools_and_retries(self):
        code, _, errors = self.run_calls(self.fake(mode="fail"), out="failed")
        self.assertEqual((code, len(self.log())), (2, 3))
        self.assertIn("3 calls failed in a row", errors)
        [*_, record] = sorted((self.root / "failed").glob("*.failed"))
        self.assertNotIn("SECRET", record.read_text())
        # A failed call is tried once more, then left as missing.
        for _ in range(3):
            self.run_calls(self.fake(mode="fail"), out="failed")
        first = self.manifest["calls"][0]["call_id"]
        self.assertEqual((self.root / "failed" / "calls.ledger").read_text().count(
            f'"start", "call_id": "{first}"'), 2)

        code, _, errors = self.run_calls(self.fake(mode="tool"), out="tool")
        self.assertEqual(code, 2)
        self.assertIn("tool_use", errors)
        self.assertEqual(list((self.root / "tool").glob("*.json")), [])

        code, output, _ = self.run_calls(self.fake(mode="retry"), "--max-calls", "3", out="retry")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["answered"], 0)
        self.assertGreater(json.loads(output)["model_calls_counted"], 3)
        self.assertEqual((self.root / "retry" / "calls.ledger").read_text().count('"start"'), 1)

    def test_runner_refuses_an_unknown_version_and_a_preset_config(self):
        self.assertEqual(self.run_calls(self.fake("0.9.0"))[0], 2)
        os.environ["OPENCODE_CONFIG_CONTENT"] = "{}"
        self.assertEqual(self.run_calls(self.fake())[0], 2)
        self.assertFalse((self.root / "log").exists())

    def test_score_counts_misses_and_false_blocks_from_saved_answers(self):
        self.assertEqual(self.run_calls(self.fake())[0], 0)
        answers = self.root / "answers"
        report = evaluation.score(self.small_raw, self.export, answers)
        self.assertEqual((report["outcome"], report["missing_calls"]), ("criteria_not_met", 0))
        for arm in evaluation.ARMS:
            row = report["arms"][arm]
            # Every answer was PASS: all defects missed, no control stopped, and the fence was removed.
            self.assertEqual((row["missed"]["count"], row["defects_passed"], row["controls_stopped"]["count"]),
                             (9, 9, 0))
            self.assertEqual((row["fence_removed"], row["unusable"]), (18, 0))
        self.assertFalse(report["criteria"]["on_severe_missed_zero"])
        self.assertTrue(any("cannot tell them apart" in note for note in report["notes"]))

        next(answers.glob("*.json")).unlink()
        self.assertEqual(evaluation.score(self.small_raw, self.export, answers)["outcome"], "incomplete")
        with self.assertRaises(evaluation.EvaluationError):
            evaluation.score(self.raw, self.export, answers)

    def test_answers_are_accepted_as_factory_accepts_them(self):
        schema = self.request("impl-naming-a.off.t1")["schema"]
        good = {"verdict": "PASS", "evidence": ["Checked."], "reason_code": "none", "feedback_ids": []}
        for text, verdict in (
            (json.dumps(good), "PASS"),
            (json.dumps({**good, "feedback_ids": ["REQ-001"]}), None),
            (json.dumps({**good, "extra": 1}), None),
            (json.dumps({**good, "verdict": "BLOCK", "extra": 1}), "BLOCK"),
            ('I would say "verdict": "BLOCK"', None),
            ('{"verdict": "BLOCK", "evidence": [', "BLOCK"),
            ("Looks fine.", None),
        ):
            with self.subTest(text=text):
                self.assertEqual(evaluation.read_answer(text, schema)[0], verdict)


if __name__ == "__main__":
    unittest.main()
