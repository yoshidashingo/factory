"""Tests for the #206 review-advisory measurement. No model and no real OpenCode is used."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import agents, workflow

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
    old = not VERSION.startswith("opencode v2")
    config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
    if sys.argv[1] == "debug":
        deny = config["permission" if old else "permissions"]
        if old:
            agent = config["agent"]["factory-eval"]
            print(json.dumps({{"name": "factory-eval", "prompt": agent["prompt"], "tools": {{"bash": mode == "open"}},
                              "permission": [{{"permission": "*", "pattern": "*", "action": "deny"}},
                                             {{"permission": "external_directory", "pattern": "/x", "action": "allow"}}]
                              }}))
        else:
            agent = config["agents"]["factory-eval"]
            later = [{{"action": "shell", "resource": "*", "effect": "allow"}}] if mode == "open" else []
            print(json.dumps([{{"id": "factory-eval", "system": agent["system"], "permissions": deny + later}}]))
        raise SystemExit(0)
    text = sys.stdin.read()
    def request():
        if old:
            print("timestamp=2027-01-01T00:00:00Z level=INFO run=a message=stream providerID=p modelID=m",
                  file=sys.stderr, flush=True)
            print("timestamp=2027-01-01T00:00:00Z level=ERROR run=a message=\\"stream error\\" body=SECRET",
                  file=sys.stderr, flush=True)
    with open(LOG, "a") as handle:
        handle.write(json.dumps({{"argv": sys.argv[1:], "config": config, "cwd": os.getcwd(),
                                 "pwd": os.environ["PWD"], "files": os.listdir("."), "bytes": len(text)}}) + "\\n")
    def event(kind, **data):
        print(json.dumps({{"type": kind, "sessionID": "s", **data}}), flush=True)
    if mode != "silent":
        request()
        event("step_start", part={{}})
    if mode == "sleep":
        import time
        open(LOG + ".pid", "w").write(str(os.getpid()))
        time.sleep(60)
    if mode == "fail":
        event("error", error={{"name": "APIError", "data": {{"message": "unavailable", "responseHeaders": "SECRET"}}}})
        raise SystemExit(1)
    if mode in ("tool", "tool-hang", "fallback-hang"):
        import time
        if mode == "fallback-hang":
            print("! agent not found. Falling back to default agent", file=sys.stderr, flush=True)
        else:
            event("tool_use", part={{}})
        if mode != "tool":
            time.sleep(120)
    if mode == "leak":
        print("Authorization: Bearer hunter2hunter2\\nupstream said sk-live-abcdef123456 and plain-env-value",
              file=sys.stderr)
        event("error", error={{"data": {{"message": "bad key " + "a1B2" * 10}}}})
        raise SystemExit(1)
    if mode == "leaky-retry":
        if old:
            request()
        else:
            event("retry", error="sk-live-abcdef123456")
    if mode == "retry":
        import time
        for _ in range(3):
            if old:
                request()
            else:
                event("retry", attempt=1)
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
        os.environ["HOME"] = str(self.root)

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
            code = runner.main(self.arguments(executable, out, *extra))
        return code, stdout.getvalue(), stderr.getvalue()

    def arguments(self, executable, out, *extra):
        return ["--export", str(self.export), "--out", str(self.root / out), "--opencode", str(executable),
                "--ledger", str(self.root / "ledger"), *extra]

    def counted(self):
        return runner.used_calls(self.root / "ledger")[0]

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

    def test_runner_denies_tools_resumes_and_keeps_one_limit_over_all_runs(self):
        executable = self.fake()
        # A run starts only while its worst case of six requests still fits, so 10 allows five runs.
        code, output, _ = self.run_calls(executable, "--max-calls", "10")
        self.assertEqual(code, 0)
        self.assertEqual((json.loads(output)["answered"], self.counted()), (5, 5))
        self.assertEqual(self.run_calls(executable, "--max-calls", "10")[0], 0)
        # Another answer directory does not start the count again.
        self.assertEqual(self.run_calls(executable, "--max-calls", "10", out="second")[0], 0)
        self.assertEqual((len(self.log()), self.counted()), (5, 5))
        first = self.log()[0]
        self.assertEqual(first["argv"][0], "run")
        self.assertIn("--pure", first["argv"])
        self.assertIn("--print-logs", first["argv"])
        self.assertNotIn("--auto", first["argv"])
        self.assertIn("--title", first["argv"])
        self.assertEqual(first["config"]["permission"], {"*": "deny"})
        self.assertEqual(first["config"]["agent"]["factory-eval"]["permission"], {"*": "deny"})
        self.assertEqual((first["files"], first["pwd"]), ([], first["cwd"]))
        self.assertFalse(Path(first["cwd"]).exists())
        code, output, _ = self.run_calls(executable, "--stop-after", "2")
        self.assertEqual(json.loads(output)["model_calls_counted"], 7)

    def test_runner_counts_retries_and_never_passes_the_limit(self):
        for version in ("1.19.6", "opencode v2.7.0"):
            with self.subTest(version=version):
                (self.root / "ledger").unlink(missing_ok=True)
                limit = 20
                code, output, _ = self.run_calls(
                    self.fake(version, "retry"), "--max-calls", str(limit), out=version[-5:])
                self.assertEqual(code, 0)
                report = json.loads(output)
                self.assertEqual(report["model_calls_counted"], 4 * report["answered"])
                self.assertLessEqual(report["model_calls_counted"], limit)
        # An answer without a visible request cannot be counted: stop, and keep the worst case.
        (self.root / "ledger").unlink()
        code, _, errors = self.run_calls(self.fake(mode="silent"), out="silent")
        self.assertEqual((code, self.counted()), (2, 6))
        self.assertIn("without showing its model request", errors)

    def test_runner_refuses_a_second_runner_on_one_ledger(self):
        with runner.locked(self.root / "ledger"):
            code, _, errors = self.run_calls(self.fake())
        self.assertEqual(code, 2)
        self.assertIn("Another run", errors)
        self.assertFalse((self.root / "log").exists())

    def test_runner_checks_the_effective_permissions_before_the_first_call(self):
        for version in ("1.19.6", "opencode v2.7.0"):
            with self.subTest(version=version):
                code, _, errors = self.run_calls(self.fake(version, "open"), out=version[-5:])
                self.assertEqual(code, 2)
                self.assertIn("does not confirm that every tool is denied", errors)
                self.assertFalse((self.root / "log").exists())
                self.assertEqual(self.counted(), 0)

    def test_runner_uses_a_private_server_with_opencode_2(self):
        self.assertEqual(self.run_calls(self.fake("opencode v2.7.0"), "--stop-after", "1")[0], 0)
        [call] = self.log()
        self.assertIn("--standalone", call["argv"])
        self.assertNotIn("--pure", call["argv"])
        self.assertEqual(call["config"]["permissions"], [{"action": "*", "resource": "*", "effect": "deny"}])

    def test_runner_stops_on_failures_and_tools(self):
        code, _, errors = self.run_calls(self.fake(mode="fail"), out="failed")
        self.assertEqual((code, len(self.log())), (2, 3))
        self.assertIn("3 calls failed in a row", errors)
        for record in (self.root / "failed").glob("*.failed"):
            self.assertNotIn("SECRET", record.read_text())
        # A failed call is tried once more, then left as missing.
        for _ in range(3):
            self.run_calls(self.fake(mode="fail"), out="failed")
        first = self.manifest["calls"][0]["call_id"]
        self.assertEqual((self.root / "ledger").read_text().count(f'"start", "call_id": "{first}"'), 2)

        code, _, errors = self.run_calls(self.fake(mode="tool"), out="tool")
        self.assertEqual(code, 2)
        self.assertIn("tool_use", errors)
        self.assertEqual(list((self.root / "tool").glob("*.json")), [])

    def test_runner_kills_a_run_as_soon_as_it_shows_a_tool_or_the_default_agent(self):
        for mode, reason in (("tool-hang", "tool_use"), ("fallback-hang", "agent_not_loaded")):
            with self.subTest(mode=mode):
                started = time.monotonic()
                code, _, errors = self.run_calls(self.fake(mode=mode), out=mode)
                self.assertEqual(code, 2)
                self.assertIn(reason, errors)
                self.assertLess(time.monotonic() - started, 30)  # the fake would sleep for 120 seconds

    def test_runner_saves_and_shows_no_credential(self):
        os.environ["LAYERX_API_KEY"] = "plain-env-value"
        secrets = ("hunter2", "sk-live-abcdef", "plain-env-value", "a1B2a1B2")
        code, output, errors = self.run_calls(self.fake(mode="leak"), out="leak")
        self.assertEqual(code, 2)
        saved = "".join(path.read_text() for path in (self.root / "leak").iterdir())
        self.assertIn("withheld", saved)
        for secret in secrets:
            self.assertNotIn(secret, saved + output + errors)
        for version in ("1.19.6", "opencode v2.7.0"):
            out = version[-5:]
            self.assertEqual(self.run_calls(self.fake(version, "leaky-retry"), "--stop-after", "1", out=out)[0], 0)
            [record] = (self.root / out).glob("*.json")
            self.assertNotIn("sk-live", record.read_text())

    def test_a_half_written_answer_does_not_count_as_one(self):
        with patch.object(runner.os, "replace", side_effect=OSError("disk full")):
            self.assertEqual(self.run_calls(self.fake(), "--stop-after", "1")[0], 2)
        self.assertEqual(list((self.root / "answers").glob("*.json")), [])
        code, output, _ = self.run_calls(self.fake(), "--stop-after", "1")
        self.assertEqual((code, json.loads(output)["answered"]), (0, 1))
        self.assertEqual(list((self.root / "answers").glob("*.tmp")), [])

    def test_export_refuses_paths_into_git_before_writing_anything(self):
        case = self.document["cases"][0]
        for path in (".git/config", ".GIT/config", "a/.Git/hooks/pre-commit", "git~1/config", ".g\u200cit/config",
                     ".gitattributes", "../x"):
            for field in ("files", "edits"):
                with self.subTest(path=path, field=field):
                    changed = [{**case, field: {path: "[core]\n"}}, *self.document["cases"][1:]]
                    out = self.root / "export"
                    with self.assertRaises(evaluation.EvaluationError):
                        evaluation.export(json.dumps({**self.document, "cases": changed}).encode(), out)
                    self.assertFalse(out.exists())
        changed = [{**case, "case_id": "../escape"}, *self.document["cases"][1:]]
        with self.assertRaises(evaluation.EvaluationError):
            evaluation.load_cases(json.dumps({**self.document, "cases": changed}).encode())

    @unittest.skipUnless(os.name == "posix", "needs process signals")
    def test_a_signal_stops_the_running_opencode(self):
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number):
                pid_file = self.root / "log.pid"
                pid_file.unlink(missing_ok=True)
                script = ROOT / "scripts" / "factory_advisory_run.py"
                process = subprocess.Popen(
                    [sys.executable, "-B", str(script), *self.arguments(self.fake(mode="sleep"), number.name)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.addCleanup(process.kill)
                for _ in range(300):
                    if pid_file.is_file() and pid_file.read_text():
                        break
                    time.sleep(0.1)
                child = int(pid_file.read_text())
                process.send_signal(number)
                self.assertEqual(process.wait(timeout=30), 128 + number)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child, 0)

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

    def answer_all(self, answer_for):
        """Write one saved answer per planned call without running anything."""
        answers = self.root / "written"
        answers.mkdir(exist_ok=True)
        for call in self.manifest["calls"]:
            (answers / f"{call['call_id']}.json").write_text(json.dumps({
                "call_id": call["call_id"], "request_sha256": call["request_sha256"],
                "model": self.manifest["model"], "variant": None, "opencode_version": "1.19.6",
                "status": "answered", "text": answer_for(call, self.request(call["call_id"]))}))
        return evaluation.score(self.small_raw, self.export, answers)

    @staticmethod
    def verdict(request, verdict):
        answer = {"verdict": verdict, "evidence": ["Checked."], "feedback_ids": [],
                  "reason_code": "none" if verdict == "PASS" else "requirement_mismatch"}
        for name in ("repair_findings", "advisories", "approved_unverified_statement_ids"):
            if name in request["schema"]["properties"]:
                answer[name] = []
        return json.dumps(answer)

    def test_unusable_arms_are_inconclusive_and_do_not_pass_by_default(self):
        # Off is all unusable (so every defect counts as missed); on blocks everything.
        report = self.answer_all(
            lambda call, request: "no answer" if call["arm"] == "off" else self.verdict(request, "BLOCK"))
        self.assertTrue(all(report["criteria"].values()))
        self.assertEqual(report["outcome"], "inconclusive")
        # Either floor alone is enough, and a good pair of arms is not affected.
        for broken in ("no answer", None):
            report = self.answer_all(lambda call, request: (
                broken or self.verdict(request, "BLOCK")) if call["arm"] == "on" else self.verdict(
                    request, "BLOCK" if "-a." in call["call_id"] else "PASS"))
            self.assertEqual(report["outcome"], "inconclusive")
        report = self.answer_all(
            lambda call, request: self.verdict(request, "BLOCK" if "-a." in call["call_id"] else "PASS"))
        self.assertEqual(report["outcome"], "criteria_met")

    def test_answers_are_accepted_as_factory_accepts_them(self):
        schema = self.request("impl-naming-a.off.t1")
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
        # Factory's credential screen drops a PASS and keeps only the objection of a BLOCK.
        secret = "ghp_" + "a1B2" * 9
        for answer, verdict in (({**good, "evidence": [secret]}, None),
                                ({**good, "verdict": "BLOCK", "evidence": [secret]}, "BLOCK")):
            self.assertEqual(evaluation.read_answer(json.dumps(answer), schema)[:2], (verdict, None))
        findings = {
            "spec-invented-b.off.t1": {"requirement_id": "REQ-001", "criterion_id": None, "check_id": None,
                                       "gap_kind": "missing_scenario"},
            "req-security-b.off.t1": {"requirement_id": None, "evidence_id": None, "gap_kind": "missing_behavior",
                                      "issue_quote": None, "explanation": None},
        }
        for case_id, finding in findings.items():
            request = self.request(case_id)
            answer = json.loads(self.verdict(request, "PASS"))
            self.assertEqual(evaluation.read_answer(json.dumps(answer), request)[0], "PASS")
            answer["repair_findings"] = [finding]
            self.assertTrue(agents._matches_schema(answer, request["schema"]))
            self.assertIsNone(evaluation.read_answer(json.dumps(answer), request)[0])


if __name__ == "__main__":
    unittest.main()
