#!/usr/bin/env python3
"""gap_prescan.py's offline test suite — zero network calls, zero API keys.

Proves the contract that matters for a public skill:
  - Missing `google-genai`, an older SDK without `decisions`, or an unset
    `GEMINI_API_KEY` emits a single-line notice and exits 0, leaving the
    conventional `audit` / `review` flow completely unaffected.
  - Registry and doc loading reuse `audit.py` and adapt cleanly to stage 1
    (Doc 01 only) vs stage 2 (Doc 01/02/02e/03).
  - All questions are evaluated in ONE `client.decisions.create(...)` call over
    ONE shared input prefix using the exact Gemini Decision 2 request schema
    (`true_description` / `false_description` for `noul`, list rubric for `score`).
  - Runtime API failures degrade cleanly (exit 0, 1-line notice; exit 2 only
    with `--require-model`).

    python3 tests/test_gap_prescan.py [-v]
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
PRESCAN = SCRIPTS / "gap_prescan.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

sys.path.insert(0, str(SCRIPTS))
import gap_prescan  # noqa: E402


def run_cli(
    args: list[str],
    *,
    strip_keys: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if strip_keys:
        env.pop("GEMINI_API_KEY", None)
        env.pop("GOOGLE_API_KEY", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(PRESCAN), *args],
        capture_output=True,
        text=True,
        env=env,
    )


def check_stage1_vs_full_questions() -> list[str]:
    failures: list[str] = []

    # Stage 1: only Doc 01 on disk -> 6 gap checks only; semantic/acceptance/exec skipped.
    facts1, raw1, docs1 = gap_prescan.load_spec_set(FIXTURES / "stage-draft")
    q1, meta1, notes1 = gap_prescan.build_questions(facts1, docs1)
    if sorted(docs1) != ["01"]:
        failures.append(f"stage-draft docs expected ['01'], got {sorted(docs1)}")
    expected_gap = {c[0] for c in gap_prescan.GAP_CHECKS}
    if set(q1) != expected_gap:
        failures.append(f"stage-draft questions expected {sorted(expected_gap)}, got {sorted(q1)}")
    if len(notes1) < 3:
        failures.append(f"stage-draft expected 3 skip notes (semantic/acceptance/exec), got {notes1}")
    if "_facts.yml" not in gap_prescan.build_bundle(raw1, docs1)[0]:
        failures.append("stage-draft bundle missing _facts.yml header")

    # Full set (01, 02, 02e, 03 + AC1)
    facts2, raw2, docs2 = gap_prescan.load_spec_set(FIXTURES / "tests-doc-02e")
    q2, meta2, _ = gap_prescan.build_questions(facts2, docs2)
    must_have = expected_gap | {
        "semantic.doc01_vs_doc03",
        "semantic.doc01_vs_doc02",
        "acceptance.AC1",
        "exec.doc02_executability",
    }
    missing = must_have - set(q2)
    if missing:
        failures.append(f"tests-doc-02e missing expected questions: {sorted(missing)}")
    if set(q2) != set(meta2):
        failures.append("questions keys and meta keys diverged")

    # Validate exact Gemini Decision 2 schema on every generated question.
    for qid, spec in q2.items():
        qtype = spec.get("type")
        if qtype == "noul":
            crit = spec.get("criteria") or {}
            if not crit.get("true_description") or not crit.get("false_description"):
                failures.append(f"{qid}: missing true_description/false_description")
            if "true" in crit or "false" in crit:
                failures.append(f"{qid}: used invalid criteria keys 'true'/'false'")
        elif qtype == "score":
            crit = spec.get("criteria")
            if not isinstance(crit, list) or len(crit) < 2:
                failures.append(f"{qid}: score criteria must be a list of >=2 rubric levels")
        else:
            failures.append(f"{qid}: unexpected question type {qtype!r}")

    # Retired acceptance criteria must be skipped.
    retired_facts = {
        "acceptance": [
            {"id": "AC1", "item": "kept", "status": "written"},
            {"id": "AC2", "item": "dropped", "status": "retired"},
        ]
    }
    active = [a["id"] for a in gap_prescan.active_acceptance(retired_facts)]
    if active != ["AC1"]:
        failures.append(f"retired acceptance was not filtered out: {active}")

    return failures


def check_bundle_and_truncation() -> list[str]:
    failures: list[str] = []
    _, raw, docs = gap_prescan.load_spec_set(FIXTURES / "tests-doc-02e")
    bundle, truncated = gap_prescan.build_bundle(raw, docs)
    if truncated:
        failures.append("small fixture should not be truncated")
    if "_log.md" in bundle:
        failures.append("_log.md must never be included in the bundle")
    for doc in docs.values():
        if doc["file"] not in bundle:
            failures.append(f"bundle missing doc {doc['file']}")

    short, trunc2 = gap_prescan.build_bundle(raw, docs, max_chars=80)
    if not trunc2 or "[TRUNCATED]" not in short:
        failures.append("max_chars limit did not truncate bundle cleanly")
    return failures


def check_missing_key_exits_zero_single_line() -> list[str]:
    failures: list[str] = []
    fixture = str(FIXTURES / "tests-doc-02e")

    proc = run_cli([fixture])
    if proc.returncode != 0:
        failures.append(f"missing key exited {proc.returncode}, expected 0")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) != 1:
        failures.append(f"missing key must emit exactly 1 line, got {len(lines)}: {lines!r}")
    if "skipped" not in proc.stdout.lower():
        failures.append(f"missing key notice unclear: {proc.stdout!r}")

    proc_json = run_cli(["--json", fixture])
    if proc_json.returncode != 0:
        failures.append(f"--json missing key exited {proc_json.returncode}, expected 0")
    try:
        parsed = json.loads(proc_json.stdout)
        if parsed.get("skipped") is not True:
            failures.append(f"--json missing key did not set skipped=true: {parsed}")
    except json.JSONDecodeError as exc:
        failures.append(f"--json missing key produced invalid JSON: {exc}")

    return failures


def check_missing_sdk_or_old_sdk_exits_zero() -> list[str]:
    """Simulate a machine with no google-genai, and one with an old SDK lacking `decisions`."""
    failures: list[str] = []
    fixture = str(FIXTURES / "stage-draft")

    # 1. Shadow `google.genai` with a module that raises ImportError.
    with tempfile.TemporaryDirectory() as tmp:
        pkg = Path(tmp) / "google"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "genai.py").write_text("raise ImportError('no google-genai')\n", encoding="utf-8")
        proc = run_cli(
            [fixture],
            strip_keys=False,
            extra_env={"PYTHONPATH": tmp, "GEMINI_API_KEY": "dummy-not-sent"},
        )
        if proc.returncode != 0:
            failures.append(f"missing SDK exited {proc.returncode}, expected 0: {proc.stderr}")
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        if len(lines) != 1 or "google-genai" not in lines[0]:
            failures.append(f"missing SDK expected 1-line google-genai notice, got: {lines!r}")

    # 2. Shadow `google.genai` with an older Client lacking `.decisions`.
    with tempfile.TemporaryDirectory() as tmp:
        pkg = Path(tmp) / "google"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "genai.py").write_text("class Client:\n    pass\n", encoding="utf-8")
        proc = run_cli(
            [fixture],
            strip_keys=False,
            extra_env={"PYTHONPATH": tmp, "GEMINI_API_KEY": "dummy-not-sent"},
        )
        if proc.returncode != 0:
            failures.append(f"old SDK without decisions exited {proc.returncode}, expected 0")
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        if len(lines) != 1 or "Decisions API" not in lines[0]:
            failures.append(f"old SDK expected 1-line Decisions API notice, got: {lines!r}")

    return failures


def check_exit_codes_and_validation() -> list[str]:
    failures: list[str] = []
    fixture = str(FIXTURES / "stage-draft")

    probe = run_cli(["--check-setup"])
    if probe.returncode != 1:
        failures.append(f"--check-setup without key exited {probe.returncode}, expected 1")
    if "conventional flow unaffected" not in probe.stdout:
        failures.append("--check-setup did not clarify conventional flow is unaffected")

    req = run_cli(["--require-model", fixture])
    if req.returncode != 2:
        failures.append(f"--require-model without key exited {req.returncode}, expected 2")
    if req.stdout.strip():
        failures.append("--require-model printed to stdout instead of stderr")

    nomodel = run_cli(["--no-model", fixture])
    if nomodel.returncode != 0:
        failures.append(f"--no-model exited {nomodel.returncode}, expected 0")
    if "nothing sent" not in nomodel.stdout.lower():
        failures.append(f"--no-model output unclear: {nomodel.stdout!r}")

    with tempfile.TemporaryDirectory() as tmp:
        nonset = run_cli(["--no-model", tmp])
    if nonset.returncode == 0 or "not a feature-spec set" not in (nonset.stderr + nonset.stdout):
        failures.append("directory without _facts.yml was not refused")

    bad_group = run_cli(["--no-model", "--checks", "bogus", fixture])
    if bad_group.returncode == 0:
        failures.append("unknown --checks group exited 0")

    bad_thresh = run_cli(["--no-model", "--threshold", "1.5", fixture])
    if bad_thresh.returncode == 0:
        failures.append("out-of-range --threshold exited 0")

    return failures


def check_mocked_single_call_and_formatting() -> list[str]:
    failures: list[str] = []
    spec_dir = FIXTURES / "tests-doc-02e"
    facts, raw, docs = gap_prescan.load_spec_set(spec_dir)
    questions, meta, notes = gap_prescan.build_questions(facts, docs)
    bundle, truncated = gap_prescan.build_bundle(raw, docs)

    calls: list[dict] = []

    class FakeDecisions:
        def create(self, **kwargs):
            calls.append(kwargs)
            answers = {}
            for qid, qspec in kwargs["questions"].items():
                if qspec["type"] == "noul":
                    p = 0.85 if qid in ("gap.unauth_endpoint", "semantic.doc01_vs_doc03") else 0.15
                    answers[qid] = SimpleNamespace(type="noul", noul=p, confidence=max(p, 1 - p))
                else:
                    answers[qid] = SimpleNamespace(type="score", score=2.1, confidence=0.88)
            usage = SimpleNamespace(total_input_tokens=1234, total_output_tokens=0, total_tokens=1234)
            return SimpleNamespace(answers=answers, usage=usage)

    fake_client = SimpleNamespace(decisions=FakeDecisions())
    payload = gap_prescan.run_prescan(fake_client, bundle, questions, meta)

    if len(calls) != 1:
        failures.append(f"expected exactly 1 decisions.create call, got {len(calls)}")
    else:
        call = calls[0]
        if call["model"] != "gemini-decision-2":
            failures.append(f"unexpected model {call['model']!r}")
        if not (isinstance(call["input"], list) and len(call["input"]) == 1 and call["input"][0].get("type") == "text"):
            failures.append("input must be a single shared text content block")
        if set(call["questions"]) != set(questions):
            failures.append("questions passed to client did not match built questions")

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = gap_prescan.format_report(
            spec_dir, payload, docs, notes, truncated,
            threshold=0.60, exec_threshold=2.50, as_json=True,
        )
    if rc != 0:
        failures.append(f"format_report returned {rc}")
    report_data = json.loads(buf.getvalue())
    # 2 flagged nouls (0.85 > 0.60) + 1 flagged score (2.1 < 2.50) = 3
    if report_data.get("flagged_count") != 3:
        failures.append(f"expected flagged_count=3, got {report_data.get('flagged_count')}")
    if report_data["usage"]["input_tokens"] != 1234 or report_data["usage"]["output_tokens"] != 0:
        failures.append(f"unexpected usage payload: {report_data['usage']}")

    # Text formatting smoke check
    txt_buf = io.StringIO()
    with redirect_stdout(txt_buf):
        gap_prescan.format_report(
            spec_dir, payload, docs, notes, truncated,
            threshold=0.60, exec_threshold=2.50, as_json=False,
        )
    txt = txt_buf.getvalue()
    if "[FLAG]" not in txt or "Summary: 3/" not in txt:
        failures.append(f"text report missing expected flags/summary:\n{txt}")

    return failures


def check_no_env_files_in_repo() -> list[str]:
    """Public skill guard: no .env files shipped in the repository."""
    failures: list[str] = []
    for candidate in (ROOT / ".env", ROOT / ".env.local", SCRIPTS / ".env"):
        if candidate.exists():
            failures.append(f"env file found in public skill repo: {candidate}")
    return failures


def check_path_confinement_and_error_redaction() -> list[str]:
    """Security boundary: escaping doc paths/symlinks are never read, and API keys
    are redacted if an exception message ever echoes them."""
    failures: list[str] = []

    # 1. Existing fixture with docs[].file escaping spec_dir (`../...`).
    escaping = FIXTURES / "render-escaping-doc"
    if escaping.is_dir():
        _, _, docs = gap_prescan.load_spec_set(escaping)
        for doc in docs.values():
            if ".." in doc["file"] or doc["file"].startswith("/"):
                failures.append(f"escaping doc path was read: {doc['file']!r}")

    # 2. Symlink inside spec_dir pointing outside spec_dir must not be read.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        secret_file = root / "outside-secret.txt"
        secret_file.write_text("TOP_SECRET_MARKER_DO_NOT_EXFILTRATE", encoding="utf-8")
        spec = root / "spec"
        spec.mkdir()
        (spec / "_facts.yml").write_text(
            "feature: sym\nstatus: draft\ndocs:\n"
            "  - { id: '01', file: 01-link.md, stage: draft }\n"
            "  - { id: '02', file: ../outside-secret.txt, stage: draft }\n",
            encoding="utf-8",
        )
        (spec / "01-link.md").symlink_to(secret_file)
        _, raw, docs = gap_prescan.load_spec_set(spec)
        bundle, _ = gap_prescan.build_bundle(raw, docs)
        if "TOP_SECRET_MARKER_DO_NOT_EXFILTRATE" in bundle:
            failures.append("symlink or traversal allowed reading file outside spec_dir")

    # 3. Error redaction strips active secret, Google key-shaped tokens, ?key= params, and newlines.
    fake_secret = "my-super-secret-value-123"
    fake_google_tok = "AIza" + "SyTestRedaction0000000000000000"
    exc = RuntimeError(
        f"403 failed on https://example.invalid/v1beta/decisions?key={fake_secret}\n"
        f"header={fake_secret} token={fake_google_tok}"
    )
    sanitized = gap_prescan.sanitize_error(exc, secret=fake_secret)
    if fake_secret in sanitized or fake_google_tok[:12] in sanitized or "\n" in sanitized:
        failures.append(f"sanitize_error leaked secret or newline: {sanitized!r}")

    return failures


CHECKS = (
    check_stage1_vs_full_questions,
    check_bundle_and_truncation,
    check_missing_key_exits_zero_single_line,
    check_missing_sdk_or_old_sdk_exits_zero,
    check_exit_codes_and_validation,
    check_mocked_single_call_and_formatting,
    check_no_env_files_in_repo,
    check_path_confinement_and_error_redaction,
)


def main() -> int:
    verbose = "-v" in sys.argv[1:]
    failures: list[str] = []
    for fn in CHECKS:
        try:
            f = fn()
        except Exception as exc:  # noqa: BLE001
            f = [f"{fn.__name__} raised {type(exc).__name__}: {exc}"]
        if verbose:
            print(f"{fn.__name__}: {'FAIL' if f else 'ok'}")
        failures += f

    if failures:
        print(f"\n{len(failures)} failure(s):")
        for f in failures:
            print(f"  - {f}")
        return 1
    print(f"\n{len(CHECKS)}/{len(CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
