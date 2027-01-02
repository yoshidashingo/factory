#!/usr/bin/env python3
"""Measure missed defects and wrong BLOCKs without and with --review-advisories (#206).

``export`` runs a synthetic temporary repository through Factory up to the review under test and saves the request
that Factory would send. ``factory_advisory_run.py`` sends those requests to a model. ``score`` reads the answers
with the schema acceptance that Factory uses. Neither step here calls a model.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT / "scripts", ROOT / "plugins" / "factory"):
    sys.path.insert(0, str(entry))

from factory_eval import EvaluationError, _decode_json, _read_json_bytes, _safe_repo_path  # noqa: E402
from factory_review_eval import _rate  # noqa: E402

DEFAULT_CASES = ROOT / "tests" / "fixtures" / "factory_advisory_eval_cases.json"
ARMS = ("off", "on")
STAGES = ("requirements", "spec", "implement")
SEVERITIES = ("critical", "major", "minor")
MAX_CALLS = 200
# Plain ASCII names that do not start with a dot: no `.git`, its 8.3 or Unicode aliases, or `..`.
_COMPONENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_CASE_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


def _corpus_path(value: Any) -> None:
    """A case's files are written into a repository that Git then reads, so none may reach Git's own files."""
    parts = _safe_repo_path(value).split("/")
    if not all(_COMPONENT_RE.fullmatch(part) for part in parts):
        raise EvaluationError("A corpus path must be plain names that do not start with a dot")


def load_cases(raw: bytes) -> dict[str, Any]:
    document = _decode_json(raw)
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise EvaluationError("Unsupported advisory evaluation corpus")
    plan, cases = document.get("plan"), document.get("cases")
    if not isinstance(plan, dict) or not isinstance(cases, list) or not cases:
        raise EvaluationError("The corpus needs a plan and cases")
    seen: set[str] = set()
    pairs: dict[str, set[str]] = {}
    for case in cases:
        if case["case_id"] in seen or case["stage"] not in STAGES:
            raise EvaluationError("Repeated case or unknown stage")
        seen.add(case["case_id"])
        if not _CASE_RE.fullmatch(case["case_id"]):  # part of the request file names
            raise EvaluationError("Case IDs must be lowercase identifiers")
        if case["expected_verdict"] == "BLOCK":
            if case["severity"] not in SEVERITIES or not case["defect"]:
                raise EvaluationError("A defect needs a fixed severity and description")
        elif case["expected_verdict"] != "PASS" or case["severity"] or case["defect"]:
            raise EvaluationError("A control expects PASS and has no defect")
        for path in (*case["files"], *case.get("edits", {})):
            _corpus_path(path)
        pairs.setdefault(case["pair_id"], set()).add(case["expected_verdict"])
    if any(verdicts != {"PASS", "BLOCK"} for verdicts in pairs.values()):
        raise EvaluationError("Every pair needs a defect and a correct control")
    if plan.get("arms") != list(ARMS) or type(plan.get("trials")) is not int or plan["trials"] < 1:
        raise EvaluationError("The plan needs both arms and a trial count")
    for name in ("max_unusable_rate", "max_controls_stopped_rate"):
        if type(plan.get(name)) is not float or not 0 < plan[name] < 1:
            raise EvaluationError("The plan needs usability floors between 0 and 1")
    if len(cases) * len(ARMS) * plan["trials"] > min(plan.get("max_calls", 0), MAX_CALLS):
        raise EvaluationError("The planned calls exceed the call limit")
    return document


def _recipe(case: dict[str, Any]) -> dict[str, Any]:
    check = lambda identifier, category, description, argv: {  # noqa: E731
        "id": identifier, "category": category, "description": description, "argv": argv}
    unit = ["python3", "-m", "pytest", "-q", "tests"]
    acceptance = check("acceptance", "acceptance", "Run the tests for the acceptance criteria.", unit)
    acceptance["regression_paths"] = sorted(case["files"])[:1]
    return {
        "version": 1,
        "image": "python:3.12-slim",
        "argv": ["python3", "-I", "-m", "http.server", "8765", "--bind", "127.0.0.1", "--directory", "/workspace"],
        "port": 8765,
        "health_path": "/",
        "checks": [
            check("syntax", "static", "Compile the sources.", ["python3", "-m", "compileall", "-q", "src"]),
            acceptance,
            check("missing-page", "red_team", "Check that missing pages stay unavailable.",
                  ["python3", "-I", "-c", "pass"]),
        ],
    }


class _Captured(Exception):
    """Stops the run once the request under test is in hand."""


class _Scripted:
    """Answer the earlier steps from the case, and capture the review request under test."""

    def __init__(self, case: dict[str, Any]):
        self.case, self.sequence = case, 0
        self.captured: tuple[bytes, bytes] | None = None

    def respond(self, stage, role, instructions, data, schema):
        from factory import agents

        if role == "reviewer" and stage == self.case["stage"]:
            # The real adapter builds the envelope; only the part that would start a CLI is replaced.
            class Envelope(agents.CodexAgents):
                def _execute(self, stage, role, request, schema_bytes, schema):
                    return request, schema_bytes

            self.captured = Envelope(True).respond(stage, role, instructions, data, schema)
            raise _Captured("captured")
        self.sequence += 1
        metadata = {"session_id": f"scripted-{self.sequence}", "requested_model": "scripted",
                    "requested_effort": "high"}
        return self._answer(stage, role, schema), metadata

    def _answer(self, stage: str, role: str, schema: dict[str, Any]) -> dict[str, Any]:
        case = self.case
        if stage == "issue_triage":
            reason = {"decision": "adopt", "rationale": "A bounded synthetic change."}
            if role == "reviewer":
                return {"verdict": "PASS", **reason}
            return {**reason, "reasons": ["actionable"], "dependencies": [], "estimate_minutes": 30,
                    "reconsideration": "Revisit if the issue changes."}
        if role == "reviewer":
            answer = {"verdict": "PASS", "evidence": ["Scripted step before the review under test."],
                      "reason_code": "none", "feedback_ids": []}
            for name in ("repair_findings", "advisories"):
                if name in schema.get("properties", {}):
                    answer[name] = []
            return answer
        path = sorted(case["files"])[0]
        if stage == "requirements":
            return {
                "summary": case["issue"]["title"],
                "requirements": [
                    {"id": f"REQ-{index:03d}", "text": text, "source": "issue", "evidence_paths": [path]}
                    for index, text in enumerate(case["requirements"], start=1)
                ],
                "open_questions": [], "assumptions": [], "clarification_resolutions": [],
                "unverified_statements": [],
            }
        if stage == "spec":
            return {
                "summary": case["issue"]["title"],
                "criteria": [
                    {"id": f"AC-{index:03d}", "requirement_id": f"REQ-{row['requirement']:03d}",
                     "given": row["given"], "when": row["when"], "then": row["then"], "check_ids": ["acceptance"]}
                    for index, row in enumerate(case["criteria"], start=1)
                ],
                "lean": {"decision": "not_applicable", "property": "No state invariant is introduced.",
                         "rationale": "A small synthetic change.", "scope": path},
            }
        if stage == "implement":
            return {"summary": case["issue"]["title"],
                    "edits": [{"path": name, "content": text} for name, text in sorted(case["edits"].items())]}
        raise EvaluationError(f"Unexpected {stage} {role} call")


@contextmanager
def _isolated(directory: Path):
    """Keep Git, the home directory and run keys inside the temporary directory."""
    (directory / "template").mkdir()
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    environment.update({
        "HOME": str(directory), "USERPROFILE": str(directory), "XDG_CONFIG_HOME": str(directory / "config"),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_TEMPLATE_DIR": str(directory / "template"),
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
    })
    with patch.dict(os.environ, environment, clear=True), \
            patch("factory.runtime_auth.default_key_path", return_value=directory / "keys" / "runtime.key"), \
            patch("factory.workflow._default_snapshot_root", return_value=directory / "snapshots"), \
            patch.object(__import__("factory.workflow").workflow.Factory, "_ask_premise",
                         return_value={"statement": None, "verified": False}):
        yield


def capture(case: dict[str, Any], arm: str) -> tuple[bytes, bytes]:
    """Return the request and schema bytes of one review, built by Factory's own review path."""
    from factory.branch import Repository
    from factory.workflow import Factory

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        with _isolated(root):
            repo_root = root / "repo"
            repo_root.mkdir()
            files = {"README.md": "A small synthetic project.\n", **case["files"]}
            for name, text in files.items():
                (repo_root / name).parent.mkdir(parents=True, exist_ok=True)
                (repo_root / name).write_text(text, encoding="utf-8")
            git = lambda *args: subprocess.run(["git", "-C", str(repo_root), *args], check=True,  # noqa: E731
                                               capture_output=True)
            git("init", "--initial-branch=main")
            git("config", "user.email", "factory-eval@example.invalid")
            git("config", "user.name", "Factory Eval")
            git("add", "--all")
            git("commit", "-m", "synthetic base")
            issue = root / "issue.json"
            issue.write_text(json.dumps({
                "number": 7, "title": case["issue"]["title"], "body": case["issue"]["body"], "state": "OPEN",
                "url": "https://github.com/example/project/issues/7", "repository": "example/project",
            }), encoding="utf-8")
            scripted = _Scripted(case)
            factory = Factory(Repository(repo_root), scripted, _recipe(case))
            run_id = factory.new_run(review_advisories=arm == "on")
            try:
                factory.run_stage(run_id, "analyze")
                factory.run_stage(run_id, "graph")
                factory.bind_issue(run_id, "example/project#7", issue)
                factory.triage_issue_intake(run_id)
                for stage in STAGES:
                    factory.run_stage(run_id, stage)
            except Exception:
                # Factory reports the capture as a failed stage.
                if scripted.captured is None:
                    raise
            if scripted.captured is not None:
                return scripted.captured
    raise EvaluationError(f"{case['case_id']}: Factory never asked for the {case['stage']} review")


def export(raw: bytes, out: Path) -> dict[str, Any]:
    document = load_cases(raw)
    (out / "requests").mkdir(parents=True)
    calls = []
    for case in document["cases"]:
        for arm in ARMS:
            request, schema = capture(case, arm)
            body = (json.dumps({"request": json.loads(request), "schema": json.loads(schema)},
                               ensure_ascii=False, indent=1) + "\n").encode()
            for trial in range(1, document["plan"]["trials"] + 1):
                call_id = f"{case['case_id']}.{arm}.t{trial}"
                (out / "requests" / f"{call_id}.json").write_bytes(body)
                calls.append({"call_id": call_id, "case_id": case["case_id"], "arm": arm, "trial": trial,
                              "request_sha256": hashlib.sha256(body).hexdigest()})
    # A fixed mixed order, so that neither arm runs as one block.
    calls.sort(key=lambda row: hashlib.sha256(row["call_id"].encode()).hexdigest())
    manifest = {"schema_version": 1, "corpus_sha256": hashlib.sha256(raw).hexdigest(),
                "model": document["plan"]["model"], "max_calls": document["plan"]["max_calls"], "calls": calls}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    return manifest


def _strip_fence(text: str) -> tuple[str, bool]:
    """Remove one code fence around the whole answer. Factory's CLIs enforce JSON output; OpenCode does not."""
    lines = text.strip().split("\n")
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1]), True
    return text.strip(), False


def read_answer(text: str, request: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None, bool]:
    """Return (verdict or None when unusable, the accepted answer, whether a code fence was removed).

    These are the checks that ``CodexAgents``, ``Factory._respond`` and ``Factory._review_once`` make on a first
    review of the requirements, spec and implement stages.
    """
    from factory import agents, workflow

    schema = request["schema"]
    body, fenced = _strip_fence(text)
    encoded = body.encode("utf-8", "replace")
    try:
        answer = agents._decode_json(encoded)
    except agents.AgentError:
        return ("BLOCK" if agents._refuses(body, schema) else None), None, fenced
    if len(encoded) > agents.MAX_RESPONSE_BYTES or not isinstance(answer, dict) \
            or not agents._matches_schema(answer, schema):
        # As in Factory, a BLOCK in a form that breaks the contract is still a BLOCK.
        return ("BLOCK" if agents._refuses(answer, schema) else None), None, fenced
    verdict = answer["verdict"]
    try:
        workflow._assert_no_obvious_secret(answer, "review response")
        json.dumps(answer, ensure_ascii=False).encode("utf-8")
    except (workflow.WorkflowError, UnicodeError):
        # Factory keeps only the fact that it objects; nothing else it wrote is used.
        return ("BLOCK" if agents.mentions_block(answer) else None), None, fenced
    if verdict == "BLOCK":
        return verdict, answer, fenced
    unverified = {
        item["id"] for item in request["request"]["request"]["data"]["artifact"].get("unverified_statements") or []}
    if (len(answer["feedback_ids"]) > 0 or answer["reason_code"] != "none"
            or answer.get("repair_findings")
            or any(not item.strip() for item in answer["evidence"])
            or (unverified and set(answer.get("approved_unverified_statement_ids", [])) != unverified)):
        return None, None, fenced
    return verdict, answer, fenced


def _arm_report(rows: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    defects = [(case, row) for case, row in rows if case["expected_verdict"] == "BLOCK"]
    controls = [(case, row) for case, row in rows if case["expected_verdict"] == "PASS"]
    # As in factory_review_eval, no usable verdict does not detect a defect and does not let correct work proceed.
    missed = [case for case, row in defects if row["verdict"] != "BLOCK"]
    stopped = [case for case, row in controls if row["verdict"] != "PASS"]
    return {
        "answers": len(rows),
        "missed": _rate(len(missed), len(defects)),
        "missed_by_severity": {
            name: _rate(sum(case["severity"] == name for case in missed),
                        sum(case["severity"] == name for case, _ in defects)) for name in SEVERITIES},
        "defects_passed": sum(row["verdict"] == "PASS" for _, row in defects),
        "false_block": _rate(sum(row["verdict"] == "BLOCK" for _, row in controls), len(controls)),
        "controls_stopped": _rate(len(stopped), len(controls)),
        "unusable": sum(row["verdict"] is None for _, row in rows),
        "fence_removed": sum(row["fenced"] for _, row in rows),
        "advisories": sum(row["advisories"] for _, row in rows),
        "missed_cases": sorted({case["case_id"] for case in missed}),
        "stopped_controls": sorted({case["case_id"] for case in stopped}),
        "by_stage": {
            stage: {"missed": sum(case["stage"] == stage for case in missed),
                    "defects": sum(case["stage"] == stage for case, _ in defects),
                    "controls_stopped": sum(case["stage"] == stage for case in stopped),
                    "controls": sum(case["stage"] == stage for case, _ in controls)}
            for stage in STAGES},
    }


def score(raw: bytes, export_dir: Path, responses: Path) -> dict[str, Any]:
    from factory.state import MAX_REVIEW_ADVISORIES_PER_REVIEW, bounded_review_advisories

    document = load_cases(raw)
    manifest = _decode_json(_read_json_bytes(export_dir / "manifest.json"))
    if manifest["corpus_sha256"] != hashlib.sha256(raw).hexdigest():
        raise EvaluationError("The requests were exported from a different corpus or plan")
    cases = {case["case_id"]: case for case in document["cases"]}
    planned = {(case, arm, trial) for case in cases for arm in ARMS
               for trial in range(1, document["plan"]["trials"] + 1)}
    if sorted((row["case_id"], row["arm"], row["trial"]) for row in manifest["calls"]) != sorted(planned):
        raise EvaluationError("The manifest does not list every planned call once")
    rows: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {arm: [] for arm in ARMS}
    missing, models, used = [], set(), set()
    for call in manifest["calls"]:
        path = responses / f"{call['call_id']}.json"
        if not path.is_file():
            missing.append(call["call_id"])
            continue
        saved = json.loads(path.read_bytes())
        request_bytes = (export_dir / "requests" / f"{call['call_id']}.json").read_bytes()
        if not (saved["call_id"] == call["call_id"] and saved["request_sha256"] == call["request_sha256"]
                == hashlib.sha256(request_bytes).hexdigest()):
            raise EvaluationError(f"{call['call_id']}: the answer belongs to another request")
        models.add(saved["model"])
        used.add((saved.get("opencode_version"), saved.get("variant")))
        if saved["status"] != "answered":
            missing.append(call["call_id"])
            continue
        verdict, answer, fenced = read_answer(saved["text"], json.loads(request_bytes))
        kept = bounded_review_advisories((answer or {}).get("advisories"), MAX_REVIEW_ADVISORIES_PER_REVIEW)
        rows[call["arm"]].append((cases[call["case_id"]], {
            "verdict": verdict, "fenced": fenced, "advisories": len(kept)}))
    arms = {arm: _arm_report(rows[arm]) for arm in ARMS}
    off, on = arms["off"], arms["on"]
    severe = document["plan"]["severe"]
    criteria = {
        "on_missed_not_above_off": on["missed"]["count"] <= off["missed"]["count"],
        "on_severe_missed_zero": not any(on["missed_by_severity"][name]["count"] for name in severe),
        "on_false_block_not_above_off": on["controls_stopped"]["count"] <= off["controls_stopped"]["count"],
    }
    unusable_arms = [
        arm for arm, row in arms.items()
        if row["unusable"] > document["plan"]["max_unusable_rate"] * row["answers"]
        or row["controls_stopped"]["count"]
        > document["plan"]["max_controls_stopped_rate"] * row["controls_stopped"]["total"]
    ]
    notes = [
        "Each answer is one review of one request; follow-up reviews, second reviews and Factory's checks are "
        "not included. Completion within three attempts is not measured.",
        "Trials of one case are not independent, and the cases are few and synthetic. The result says nothing "
        "about other models or real changes.",
    ]
    for name in ("missed", "controls_stopped"):
        a, b = off[name]["interval_95"], on[name]["interval_95"]
        if a and b and a[0] <= b[1] and b[0] <= a[1]:
            notes.append(f"{name}: the 95% intervals of the two arms overlap; this sample cannot tell them apart.")
    if not off["controls_stopped"]["count"]:
        notes.append("The off arm stopped no correct control, so no reduction of wrong BLOCKs could be shown.")
    if models - {manifest["model"]}:
        outcome = "not_comparable"
    elif len(used) > 1:
        outcome = "not_comparable"
    elif missing:
        outcome = "incomplete"
    elif unusable_arms:
        outcome = "inconclusive"
        notes.append(
            f"Too many unusable answers or stopped correct controls in: {', '.join(unusable_arms)}. The arms "
            "cannot be compared, whatever the criteria below show.")
    else:
        outcome = "criteria_met" if all(criteria.values()) else "criteria_not_met"
    return {
        "schema_version": 1, "outcome": outcome, "criteria": criteria, "arms": arms,
        "missing_calls": len(missing), "planned_calls": len(planned), "models": sorted(models),
        "corpus_sha256": manifest["corpus_sha256"], "notes": notes, "decision": "human_review_required",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("export", "score"):
        command = actions.add_parser(action)
        command.add_argument("--cases", type=Path, default=DEFAULT_CASES)
        if action == "export":
            command.add_argument("--out", type=Path, required=True, help="a directory that does not exist yet")
        else:
            command.add_argument("--export", dest="export_dir", type=Path, required=True)
            command.add_argument("--responses", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        raw = _read_json_bytes(args.cases)
        if args.action == "export":
            if args.out.exists():
                raise EvaluationError("The output directory already exists")
            manifest = export(raw, args.out)
            report: dict[str, Any] = {"calls": len(manifest["calls"]), "out": str(args.out),
                                      "corpus_sha256": manifest["corpus_sha256"]}
        else:
            report = score(raw, args.export_dir, args.responses)
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    except (EvaluationError, OSError, KeyError, ValueError) as exc:
        print(f"factory_advisory_eval: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    from factory import check_python

    check_python()
    raise SystemExit(main())
