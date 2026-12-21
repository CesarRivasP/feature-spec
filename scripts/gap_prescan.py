#!/usr/bin/env python3
"""gap_prescan.py — optional Gemini Decision 2 pre-gate over a feature-spec set.

Sends `_facts.yml` and the set's in-scope docs (01 / 02 / 02e / 03) once as a
shared input prefix to `gemini-decision-2` and evaluates bounded decision
questions in parallel:

  1. gap        — 6 `noul` checks mirroring `references/gap-sweep.md`
                  (unauthenticated endpoint, non-idempotent write, unprotected
                  PII, missing rate limit, silent fallback, unread "log it" step)
  2. semantic   — `noul` checks for prose contradictions across docs that a
                  literal value diff cannot see (e.g. Doc 01 vs Doc 03 / Doc 02)
  3. acceptance — one `noul` per active criterion in `acceptance[]` asking
                  whether Doc 02/02e/03 fail to genuinely cover it
  4. exec       — one `score` (0..4 rubric + confidence) for Doc 02
                  executability when `02` exists in the set

**A probability is a pre-gate signal, never a finding or a verdict.**
- Byte-for-byte parity, `contracts.*` JSON shapes, `doc 0X §Y` cross-refs and
  `verified.cmd` stay deterministic in `scripts/audit.py`.
- Writing concrete failure scenarios and fixes stays with the generative agent
  when a `noul` crosses `--threshold` (default `0.60`) or the Doc 02 score is
  low.

**Optional layer, zero impact on the conventional flow.**
If `google-genai` (with `decisions` support) or `GEMINI_API_KEY` is absent — or
if the API errors at runtime — this script prints a single-line notice and
exits 0 so `audit` / `review` proceed normally without breaking.

**Privacy notice (Free Tier):** on Google AI Studio's Free Tier, submitted inputs
may be used by Google to improve products. Do NOT run this helper on
confidential, client, or NDA-bound specs unless using a paid/zero-retention
billing tier.

    python3 scripts/gap_prescan.py docs/features/<slug>/
    python3 scripts/gap_prescan.py docs/features/<slug>/ --threshold 0.6 --json
    python3 scripts/gap_prescan.py --check-setup
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import audit
    import render
except ImportError as exc:  # pragma: no cover
    sys.exit(f"cannot import audit.py/render.py, which must sit beside this file: {exc}")

DEFAULT_MODEL = "gemini-decision-2"
DEFAULT_THRESHOLD = 0.60
DEFAULT_EXEC_THRESHOLD = 2.50
DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_CHARS = 800_000  # ~200K tokens; safely within 256K context window
VALID_GROUPS = ("gap", "semantic", "acceptance", "exec")


# --------------------------------------------------------------------------
# questions — all `noul` questions point in ONE direction:
#   high P(true) == probable risk / gap needing generative follow-up.
# --------------------------------------------------------------------------

GAP_CHECKS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "gap.unauth_endpoint",
        "Unauthenticated endpoint or write path",
        "Does this spec introduce or modify an HTTP endpoint, webhook, RPC, or "
        "write path without explicitly specifying authentication, authorization, "
        "or access control?",
        "A new or changed endpoint, webhook receiver, or write operation is "
        "described, and the spec omits who is allowed to call it or which auth "
        "mechanism enforces access (or assumes 'internal/local' without a "
        "mechanism).",
        "Either the spec introduces no endpoint/write path, or every new/"
        "changed endpoint and write path explicitly specifies its auth and "
        "access-control mechanism.",
    ),
    (
        "gap.non_idempotent_write",
        "Non-idempotent write or retry path",
        "Does this spec describe a state mutation, payment/write operation, or "
        "external API call that lacks idempotency or deduplication on user "
        "double-submit or provider retry/redelivery?",
        "A write, mutation, webhook handler, or third-party side-effecting call "
        "can be triggered twice (double-click, network retry, redelivery) and "
        "the spec defines no idempotency/dedupe key or safe replay behavior.",
        "Either the spec has no state-mutating/retryable write path, or it "
        "explicitly defines idempotency keys, deduplication, or safe replay.",
    ),
    (
        "gap.unprotected_pii",
        "Unprotected PII in persisted data",
        "Does this spec persist personally identifiable information (email, "
        "phone, name, address, IP, device ID) in a table, store, cache, log, or "
        "file without specifying hashing/encryption, retention, and read access "
        "control?",
        "New or expanded storage includes PII fields and omits protection "
        "(hashing/minimization), retention policy, or explicit read access "
        "control.",
        "Either no PII is persisted, or every persisted PII field has stated "
        "protection/minimization, retention fate, and access control.",
    ),
    (
        "gap.missing_rate_limit",
        "Missing rate-limit handling",
        "Does this spec call a third-party API or auth provider without "
        "specifying its numeric rate limit and an explicit UI/code branch for "
        "throttled (429 / retry-window) responses?",
        "The spec relies on a third-party API or auth provider (including retry "
        "affordances) and omits the rate limit or leaves throttled responses to "
        "a generic error path.",
        "Either no third-party/auth API is called, or rate limits and explicit "
        "throttled-response handling are specified.",
    ),
    (
        "gap.silent_fallback",
        "Silent fallback or unverified config path",
        "Does this spec contain a provider configuration, error branch, early "
        "return, or fallback path that can fail silently (no error, no signal, "
        "or unverified allowlist/redirect/region config) without an explicit "
        "verification step or observable failure state?",
        "A misconfiguration, offline failure, or fallback branch would produce "
        "no visible error or alert and the spec does not require executing/verifying "
        "it or surfacing the failure.",
        "Every error branch, offline path, and config-dependent fallback has "
        "explicit observable handling or mandatory execution verification.",
    ),
    (
        "gap.unread_log_step",
        "Observability / 'log it' step with no reader",
        "Does this spec rely on a logging, telemetry, or observability step "
        "without naming who reads it, which query/alert reaches it, or when it "
        "is checked?",
        "The spec says to 'log it' or emit telemetry/metrics to close a gap, "
        "without specifying a concrete destination, alert, query, or operator "
        "who actually reads it.",
        "Either the spec does not rely on logging as a control/mitigation, or "
        "every observability step names its concrete destination, query/alert, "
        "and reader.",
    ),
)

DOC02_EXEC_RUBRIC: list[str] = [
    "0 — Unexecutable: major placeholders, missing file paths, or ambiguous steps that force an implementer to guess architecture or contracts.",
    "1 — Weak: several open enumerations ('etc.'), unlabelled manual/external dependencies, or missing verification/rollback details.",
    "2 — Partial: core steps exist, but a context-free builder would still have to stop and ask questions on multiple details or constants.",
    "3 — Good: concrete paths, contracts, and steps throughout; only minor edge-case clarifications might be needed.",
    "4 — Context-free ready: a builder with zero prior context can follow Doc 02 literally from start to finish without stopping to ask a question.",
]


def noul_question(instructions: str, true_desc: str, false_desc: str) -> dict[str, Any]:
    """Build a Gemini Decision 2 NoulQuestionParam dict."""
    return {
        "type": "noul",
        "instructions": instructions,
        "criteria": {
            "true_description": true_desc,
            "false_description": false_desc,
        },
    }


def score_question(instructions: str, rubric: list[str]) -> dict[str, Any]:
    """Build a Gemini Decision 2 ScoreQuestionParam dict."""
    return {
        "type": "score",
        "instructions": instructions,
        "criteria": rubric,
    }


# --------------------------------------------------------------------------
# spec loading (reusing audit.py — never re-implementing registry logic)
# --------------------------------------------------------------------------

def load_spec_set(spec_dir: Path) -> tuple[dict, str, dict[str, dict[str, str]]]:
    """Load `_facts.yml` and in-scope docs via `audit.py`, confined to `spec_dir`.

    Returns `(facts, facts_raw, docs_by_id)` where `docs_by_id` maps doc id
    (e.g. `"01"`, `"02"`, `"02e"`, `"03"`) to `{"file": ..., "role": ..., "text": ...}`.
    Every registry-supplied path is confined to `spec_dir` via `render.confined()`
    so `docs[].file` traversal or symlinks cannot exfiltrate files outside the set.
    `_log.md` is never included.
    """
    spec_root = spec_dir.resolve()
    facts_path = render.confined(spec_root, "_facts.yml")
    if facts_path is None or not facts_path.is_file():
        sys.exit(f"no _facts.yml in {spec_dir} — not a feature-spec set.")

    facts_raw = facts_path.read_text(encoding="utf-8")
    facts = audit.load_facts(facts_path)
    _, in_scope, _ = audit.resolve_stage(facts, spec_root)

    docs_by_id: dict[str, dict[str, str]] = {}
    for d in in_scope:
        if not d.get("exists"):
            continue
        raw_file = str(d.get("file") or "")
        doc_path = render.confined(spec_root, raw_file)
        if doc_path is None or not doc_path.is_file():
            continue
        if doc_path.name == "_log.md":
            continue
        doc_id = str(d.get("id") or doc_path.stem.split("-", 1)[0])
        docs_by_id[doc_id] = {
            "file": raw_file,
            "role": str(d.get("role") or ""),
            "text": doc_path.read_text(encoding="utf-8"),
        }

    if not docs_by_id:
        for path in sorted(spec_root.glob("[0-9][0-9]*.md")):
            confined_path = render.confined(spec_root, path.name)
            if confined_path is None or not confined_path.is_file():
                continue
            doc_id = confined_path.stem.split("-", 1)[0]
            docs_by_id[doc_id] = {
                "file": confined_path.name,
                "role": "",
                "text": confined_path.read_text(encoding="utf-8"),
            }

    return facts, facts_raw, docs_by_id


def active_acceptance(facts: dict) -> list[dict[str, str]]:
    """Return active (non-retired) acceptance criteria via `audit.normalize_acceptance`.

    Falls back to raw `text` / `description` if `item`/`claim` is empty so both
    older and newer registry shapes work without dropping criteria.
    """
    raw_list = facts.get("acceptance") or []
    normalized = audit.normalize_acceptance(facts)
    out: list[dict[str, str]] = []
    for i, entry in enumerate(normalized):
        if entry.get("status") == "retired":
            continue
        text = entry.get("item") or ""
        if not text and i < len(raw_list) and isinstance(raw_list[i], dict):
            text = str(raw_list[i].get("text") or raw_list[i].get("description") or "")
        out.append({
            "id": entry["id"],
            "text": text.strip(),
            "status": entry.get("status") or "",
        })
    return out


def build_bundle(facts_raw: str, docs_by_id: dict[str, dict[str, str]],
                 max_chars: int = DEFAULT_MAX_CHARS) -> tuple[str, bool]:
    """Assemble the single shared text input prefix for Gemini Decision 2.

    Returns `(bundle_text, truncated)`.
    """
    parts = [
        "=== FILE: _facts.yml ===",
        facts_raw.rstrip(),
    ]
    for doc_id in sorted(docs_by_id):
        doc = docs_by_id[doc_id]
        role_tag = f" (id={doc_id}, role={doc['role']})" if doc["role"] else f" (id={doc_id})"
        parts.append(f"\n=== FILE: {doc['file']}{role_tag} ===")
        parts.append(doc["text"].rstrip())
    bundle = "\n".join(parts) + "\n"
    if len(bundle) > max_chars:
        return bundle[:max_chars] + "\n... [TRUNCATED]\n", True
    return bundle, False


def build_questions(
    facts: dict,
    docs_by_id: dict[str, dict[str, str]],
    groups: tuple[str, ...] = VALID_GROUPS,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, str]], list[str]]:
    """Build the parallel `questions` dict, display metadata, and skipped notes.

    Stage-aware:
    - `gap` always runs (stage 1 and stage 2).
    - `semantic` runs when >= 2 docs exist (Doc 01 vs Doc 03, Doc 01 vs Doc 02,
      or generic cross-doc when other pairs exist).
    - `acceptance` runs when active `acceptance[]` criteria exist AND downstream
      docs (`02` / `02e` / `03`) exist.
    - `exec` runs when `02` exists.
    """
    questions: dict[str, dict[str, Any]] = {}
    meta: dict[str, dict[str, str]] = {}
    notes: list[str] = []

    has_01 = "01" in docs_by_id
    has_02 = "02" in docs_by_id
    has_02e = "02e" in docs_by_id
    has_03 = "03" in docs_by_id
    has_downstream = has_02 or has_02e or has_03

    if "gap" in groups:
        for qid, label, instr, t_desc, f_desc in GAP_CHECKS:
            questions[qid] = noul_question(instr, t_desc, f_desc)
            meta[qid] = {"group": "gap", "kind": "noul", "label": label}

    if "semantic" in groups:
        added_sem = False
        if has_01 and has_03:
            qid = "semantic.doc01_vs_doc03"
            questions[qid] = noul_question(
                "Compare Doc 01 (master plan) and Doc 03 (stakeholder requirements) "
                "in prose. Do they contain any semantic contradiction in scope, "
                "guarantees, failure behavior, timelines, or user-visible promises "
                "that a literal value diff would miss?",
                "Doc 01 and Doc 03 state incompatible guarantees, scope boundaries, "
                "fallbacks, or promises in prose (e.g., one promises automatic "
                "recovery or full coverage while the other defers or limits it).",
                "Doc 01 and Doc 03 are semantically aligned in prose with no "
                "meaningful contradictions.",
            )
            meta[qid] = {
                "group": "semantic",
                "kind": "noul",
                "label": "Prose contradiction: Doc 01 vs Doc 03",
            }
            added_sem = True
        if has_01 and has_02:
            qid = "semantic.doc01_vs_doc02"
            questions[qid] = noul_question(
                "Compare Doc 01 (master plan) and Doc 02 (implementation) in prose. "
                "Do they contain any semantic contradiction in architecture, "
                "constraints, edge-case handling, or deferred scope that a literal "
                "value diff would miss?",
                "Doc 02 implements behavior, omits constraints, or changes scope in "
                "a way that contradicts what Doc 01 commits to.",
                "Doc 01 and Doc 02 are semantically consistent in prose.",
            )
            meta[qid] = {
                "group": "semantic",
                "kind": "noul",
                "label": "Prose contradiction: Doc 01 vs Doc 02",
            }
            added_sem = True
        if not added_sem and len(docs_by_id) >= 2:
            qid = "semantic.cross_doc"
            doc_names = ", ".join(docs_by_id[k]["file"] for k in sorted(docs_by_id))
            questions[qid] = noul_question(
                f"Compare the spec documents ({doc_names}) in prose. Do any two "
                "documents contain a semantic contradiction in scope, behavior, "
                "or guarantees that a literal value diff would miss?",
                "At least two documents make incompatible behavioral or scope "
                "claims in prose.",
                "All documents are semantically aligned in prose.",
            )
            meta[qid] = {
                "group": "semantic",
                "kind": "noul",
                "label": f"Prose contradiction across docs ({doc_names})",
            }
            added_sem = True
        if not added_sem:
            notes.append("semantic: skipped (fewer than 2 in-scope docs on disk)")

    if "acceptance" in groups:
        criteria = active_acceptance(facts)
        if not criteria:
            notes.append("acceptance: skipped (no active acceptance[] entries in _facts.yml)")
        elif not has_downstream:
            notes.append("acceptance: skipped (stage 1 — Doc 02/02e/03 not written yet)")
        else:
            downstream_names = ", ".join(
                docs_by_id[k]["file"] for k in ("02", "02e", "03") if k in docs_by_id
            )
            for crit in criteria:
                cid = crit["id"]
                ctext = crit["text"] or cid
                qid = f"acceptance.{cid}"
                questions[qid] = noul_question(
                    f"Acceptance criterion `{cid}` from `_facts.yml`: \"{ctext}\". "
                    f"Is this criterion NOT genuinely covered (missing concrete "
                    f"implementation/verification steps or stakeholder alignment) in "
                    f"the downstream docs ({downstream_names})?",
                    f"The downstream docs ({downstream_names}) omit `{cid}`, only "
                    "mention its ID superficially without concrete steps/checks, or "
                    "describe behavior that fails to satisfy it.",
                    f"The downstream docs ({downstream_names}) genuinely cover "
                    f"`{cid}` with concrete implementation/verification or aligned "
                    "requirements.",
                )
                short = ctext if len(ctext) <= 72 else ctext[:69] + "..."
                meta[qid] = {
                    "group": "acceptance",
                    "kind": "noul",
                    "label": f"{cid}: {short}",
                }

    if "exec" in groups:
        if has_02:
            qid = "exec.doc02_executability"
            questions[qid] = score_question(
                f"Score how executable `{docs_by_id['02']['file']}` is for a "
                "context-free implementer following it literally without asking "
                "the author clarifying questions.",
                DOC02_EXEC_RUBRIC,
            )
            meta[qid] = {
                "group": "exec",
                "kind": "score",
                "label": f"Executability of {docs_by_id['02']['file']} (0..4)",
            }
        else:
            notes.append("exec: skipped (Doc 02 not on disk yet)")

    return questions, meta, notes


# --------------------------------------------------------------------------
# environment / SDK detection (strictly no .env files, no leaked values)
# --------------------------------------------------------------------------

class Setup:
    """Detect whether Gemini Decision 2 is locally available without network I/O."""

    def __init__(self) -> None:
        self.key, self.key_source = self._find_key()
        self.sdk_installed, self.decisions_supported = self._check_sdk()

    @staticmethod
    def _find_key() -> tuple[str | None, str | None]:
        for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = os.environ.get(env_name, "").strip()
            if val:
                return val, f"${env_name}"
        return None, None

    @staticmethod
    def _check_sdk() -> tuple[bool, bool]:
        try:
            from google import genai
        except ImportError:
            return False, False
        return True, hasattr(genai.Client, "decisions")

    @property
    def ready(self) -> bool:
        return self.sdk_installed and self.decisions_supported and bool(self.key)

    def missing(self) -> list[str]:
        gaps: list[str] = []
        if not self.sdk_installed:
            gaps.append("google-genai")
        elif not self.decisions_supported:
            gaps.append("google-genai with Decisions API support")
        if not self.key:
            gaps.append("GEMINI_API_KEY")
        return gaps


def create_client(api_key: str) -> Any:
    """Create a single reusable `genai.Client` pinned to `v1beta`."""
    from google import genai

    return genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})


# --------------------------------------------------------------------------
# execution & parsing
# --------------------------------------------------------------------------

def _extract_usage(resp: Any) -> dict[str, int | None]:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return {"input_tokens": None, "output_tokens": None, "total_tokens": None}
    return {
        "input_tokens": getattr(usage, "total_input_tokens", None),
        "output_tokens": getattr(usage, "total_output_tokens", None),
        "total_tokens": getattr(usage, "total_tokens", None),
    }


def run_prescan(
    client: Any,
    bundle: str,
    questions: dict[str, dict[str, Any]],
    meta: dict[str, dict[str, str]],
    model: str = DEFAULT_MODEL,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Run one `client.decisions.create(...)` call over the shared bundle."""
    started = time.monotonic()
    resp = client.decisions.create(
        model=model,
        input=[{"type": "text", "text": bundle}],
        questions=questions,
        timeout=timeout,
    )
    elapsed_ms = round((time.monotonic() - started) * 1000)

    raw_answers = getattr(resp, "answers", None) or {}
    results: list[dict[str, Any]] = []
    for qid, info in meta.items():
        ans = raw_answers.get(qid)
        row: dict[str, Any] = {
            "id": qid,
            "group": info["group"],
            "kind": info["kind"],
            "label": info["label"],
        }
        if info["kind"] == "noul":
            row["p"] = float(getattr(ans, "noul")) if ans is not None and getattr(ans, "noul", None) is not None else None
            row["confidence"] = float(getattr(ans, "confidence")) if ans is not None and getattr(ans, "confidence", None) is not None else None
        elif info["kind"] == "score":
            row["score"] = float(getattr(ans, "score")) if ans is not None and getattr(ans, "score", None) is not None else None
            row["confidence"] = float(getattr(ans, "confidence")) if ans is not None and getattr(ans, "confidence", None) is not None else None
            row["max_score"] = len(DOC02_EXEC_RUBRIC) - 1
        results.append(row)

    return {
        "model": model,
        "elapsed_ms": elapsed_ms,
        "usage": _extract_usage(resp),
        "results": results,
    }


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------

_SECRET_RE = re.compile(r"(AIza[0-9A-Za-z\-_]{20,}|([?&]key=)[^&\s\"']+)")


def sanitize_error(exc: Exception, secret: str | None = None) -> str:
    """Format an exception as a single line with any API key redacted."""
    msg = " ".join(str(exc).split())
    if secret:
        msg = msg.replace(secret, "[REDACTED]")
    msg = _SECRET_RE.sub(lambda m: f"{m.group(2)}[REDACTED]" if m.group(2) else "[REDACTED]", msg)
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def emit_skip(reason: str, as_json: bool) -> int:
    """Emit a single-line non-blocking notice and exit 0."""
    if as_json:
        print(json.dumps({"skipped": True, "reason": reason}, ensure_ascii=False))
    else:
        print(f"gap_prescan: skipped ({reason}) — continuing conventional flow.")
    return 0


def format_report(
    spec_dir: Path,
    payload: dict[str, Any],
    docs_by_id: dict[str, dict[str, str]],
    notes: list[str],
    truncated: bool,
    threshold: float,
    exec_threshold: float,
    as_json: bool,
) -> int:
    flagged: list[dict[str, Any]] = []
    for row in payload["results"]:
        if row["kind"] == "noul":
            is_flag = row["p"] is not None and row["p"] > threshold
        else:
            is_flag = row["score"] is not None and row["score"] < exec_threshold
        row["flagged"] = is_flag
        if is_flag:
            flagged.append(row)

    if as_json:
        out = {
            "skipped": False,
            "spec_dir": str(spec_dir),
            "docs": [docs_by_id[k]["file"] for k in sorted(docs_by_id)],
            "truncated": truncated,
            "thresholds": {"noul": threshold, "exec_score": exec_threshold},
            "model": payload["model"],
            "elapsed_ms": payload["elapsed_ms"],
            "usage": payload["usage"],
            "notes": notes,
            "flagged_count": len(flagged),
            "results": payload["results"],
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    usage = payload["usage"]
    tok_in = usage["input_tokens"] if usage["input_tokens"] is not None else "?"
    tok_out = usage["output_tokens"] if usage["output_tokens"] is not None else 0
    doc_list = ", ".join(docs_by_id[k]["file"] for k in sorted(docs_by_id))
    print(f"# gap_prescan — {spec_dir.name} ({payload['model']})")
    print(
        f"input: _facts.yml + {doc_list or '(no docs)'} · "
        f"{len(payload['results'])} questions · {tok_in} in / {tok_out} out tok · "
        f"{payload['elapsed_ms']}ms · threshold >{threshold:.2f}"
    )
    if truncated:
        print("WARNING: input bundle exceeded --max-chars and was truncated.")
    print()

    group_titles = {
        "gap": "Gap Sweep pre-gate (noul — high P = probable gap)",
        "semantic": "Semantic audit pre-gate (noul — high P = prose contradiction)",
        "acceptance": "Acceptance coverage (noul — high P = uncovered in downstream docs)",
        "exec": "Doc 02 executability (score 0..4)",
    }
    for group in VALID_GROUPS:
        rows = [r for r in payload["results"] if r["group"] == group]
        if not rows:
            continue
        print(f"## {group_titles[group]}")
        if group != "exec":
            rows.sort(key=lambda r: -(r["p"] if r["p"] is not None else -1.0))
        for r in rows:
            tag = "FLAG" if r["flagged"] else " ok "
            if r["kind"] == "noul":
                val = "  ?  " if r["p"] is None else f"{r['p']:.2f}"
                print(f"  [{tag}] [{val}] {r['id']}: {r['label']}")
            else:
                val = "?" if r["score"] is None else f"{r['score']:.2f}/{r['max_score']}"
                conf = "?" if r["confidence"] is None else f"{r['confidence']:.2f}"
                print(f"  [{tag}] [{val}, conf={conf}] {r['id']}: {r['label']}")
        print()

    if notes:
        print("## Skipped checks")
        for n in notes:
            print(f"  - {n}")
        print()

    print(
        f"Summary: {len(flagged)}/{len(payload['results'])} flagged for generative "
        "follow-up (write concrete failure scenarios/fixes only for flagged items; "
        "deterministic parity stays in audit.py)."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec_dir", nargs="?", help="path to docs/features/<slug>/")
    ap.add_argument(
        "--checks",
        default=",".join(VALID_GROUPS),
        help=f"comma-separated groups to evaluate (default: {','.join(VALID_GROUPS)})",
    )
    ap.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_THRESHOLD,
        help=f"noul probability above which an item is flagged (default: {DEFAULT_THRESHOLD})",
    )
    ap.add_argument(
        "--exec-threshold",
        type=float,
        default=DEFAULT_EXEC_THRESHOLD,
        help=f"Doc 02 score below which it is flagged (default: {DEFAULT_EXEC_THRESHOLD})",
    )
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"decision model (default: {DEFAULT_MODEL})")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="request timeout in seconds")
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="max input chars before truncation")
    ap.add_argument("--json", action="store_true", help="emit JSON output")
    ap.add_argument(
        "--no-model",
        action="store_true",
        help="skip API call cleanly without sending any data",
    )
    ap.add_argument(
        "--require-model",
        action="store_true",
        help="exit 2 instead of skipping when SDK, key, or API call is unavailable",
    )
    ap.add_argument(
        "--check-setup",
        action="store_true",
        help="check local SDK/Decisions support and env var presence, then exit",
    )
    args = ap.parse_args(argv)

    if args.check_setup:
        setup = Setup()
        print("google-genai installed :", "yes" if setup.sdk_installed else "no")
        print("decisions API support  :", "yes" if setup.decisions_supported else "no")
        print("API key env var        :", setup.key_source if setup.key else "not set")
        print("pre-gate status        :", "available" if setup.ready else "unavailable (conventional flow unaffected)")
        return 0 if setup.ready else 1

    if not args.spec_dir:
        ap.error("spec_dir is required unless --check-setup is passed")

    groups = tuple(g.strip() for g in args.checks.split(",") if g.strip())
    unknown = [g for g in groups if g not in VALID_GROUPS]
    if unknown:
        sys.exit(f"unknown check group(s): {', '.join(unknown)}. Known: {', '.join(VALID_GROUPS)}")
    if not (0.0 <= args.threshold <= 1.0):
        sys.exit("--threshold must be between 0.0 and 1.0")

    spec_dir = Path(args.spec_dir).resolve()
    facts, facts_raw, docs_by_id = load_spec_set(spec_dir)

    if args.no_model:
        return emit_skip("--no-model passed; nothing sent", args.json)

    setup = Setup()
    if not setup.ready:
        reason = "missing " + " and ".join(setup.missing())
        if args.require_model:
            sys.stderr.write(f"gap_prescan: unavailable ({reason}) and --require-model was passed.\n")
            return 2
        return emit_skip(reason, args.json)

    questions, meta, notes = build_questions(facts, docs_by_id, groups)
    if not questions:
        return emit_skip("no applicable questions for current spec stage", args.json)

    bundle, truncated = build_bundle(facts_raw, docs_by_id, max_chars=args.max_chars)

    try:
        client = create_client(setup.key)
        payload = run_prescan(
            client=client,
            bundle=bundle,
            questions=questions,
            meta=meta,
            model=args.model,
            timeout=args.timeout,
        )
    except Exception as exc:  # noqa: BLE001 — optional pre-gate must never break flow
        reason = f"API call failed: {sanitize_error(exc, setup.key)}"
        if args.require_model:
            sys.stderr.write(f"gap_prescan: {reason}\n")
            return 2
        return emit_skip(reason, args.json)

    return format_report(
        spec_dir=spec_dir,
        payload=payload,
        docs_by_id=docs_by_id,
        notes=notes,
        truncated=truncated,
        threshold=args.threshold,
        exec_threshold=args.exec_threshold,
        as_json=args.json,
    )


if __name__ == "__main__":
    raise SystemExit(main())
