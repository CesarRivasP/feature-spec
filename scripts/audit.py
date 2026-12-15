#!/usr/bin/env python3
"""audit.py — the mechanizable half of references/audit-protocol.md.

The protocol holds 17 checks in prose and they are good. The problem is not their
content: an agent runs the checks it remembers, and in a long session it remembers a
few. A rough version of this script, with ~10 checks, found 12 / 11 / 7 findings in
three sets that had each already passed a "clean" audit done by hand against the same
protocol. None were subtle: broken anchors, a corrupted top-level key, orphan ids.

So: this script runs every check a program can run, and prints the ones it cannot as
`REQUIRES A HUMAN PASS` rather than pretending they passed. The `audit` mode is this
script FIRST, then the judgment pass over what it lists — in that order.

    python3 scripts/audit.py docs/features/<slug>/ [--repo-root DIR] [--json]
                             [--baseline FILE | --write-baseline FILE]
                             [--as-status STAGE] [--today YYYY-MM-DD]
                             [--no-matrix] [--read-line [FILE ...]]
                             [--edits-line FILE[=WHAT] ...]
                             [--entry [R<n>] --agent NAME --mode ACTION] [--index] [--doc-index [--cites KEY ...]] [--get KEY ...] [--compact] [--full]
                             [--rotate-plan]

It never executes `evidence.cmd` (protocol check 1b). A registry is a data file that
travels between repos and agents; running commands out of it because it claims they
are safe is the one thing an auditor must not do. Re-running evidence is a human step
and is listed as one.

The shared registry core is imported from render.py so the two cannot drift: a check
implemented twice is the exact defect this skill exists to prevent.
"""
from __future__ import annotations

import argparse
import atexit
from collections import Counter
import datetime
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from render import (accepted_state, build_datum_regex, collect_claims,
                        collect_datums, confined, datums_in, norm,
                        slow_path, status_gate, trace_datums, walk, yaml)
except ImportError as exc:  # pragma: no cover
    sys.exit(
        f"cannot import the shared registry core from render.py: {exc}\n"
        "audit.py and render.py deliberately share one implementation of the "
        "registry walk and the basis gates. Both must be present in scripts/."
    )

SKILL_DIR = Path(__file__).resolve().parent.parent
TEMPLATE = SKILL_DIR / "templates" / "_facts.yml.tpl"

CONTRADICTION, DRIFT, POLISH = "CONTRADICTION", "DRIFT", "POLISH"
STATUS_RANK = {"draft": 0, "reviewed": 1, "implementing": 2, "shipped": 3}

ID_CONTAINERS = ("defects", "alternatives", "limits", "contracts",
                 "acceptance", "changes", "decisions", "endpoints")
# Containers whose entries are legitimately never named in prose by key.
ORPHAN_EXEMPT = ("decisions",)
EXECUTABLE_HOW = {"shell", "git", "sql", "psql", "bash", "curl", "rg"}
TEXT_FIELDS = ("claim", "note", "because", "name", "change", "reopens_when",
               "note_ownership", "falsified_by", "what")
# A path segment may be a route group — `app/(tabs)/index.tsx` in Expo Router and
# Next.js — but only as a balanced `(name)` followed by `/`. A bare `(` is prose:
# `(screens/VideoPlayer/Layout.js:171)` is a parenthesised anchor, and letting the
# paren into the path reported 29 anchors missing across two real sets. `@` covers
# scoped packages: without it `node_modules/@d11/pkg/X.java:75` was read from `d11/`.
ANCHOR_RE = re.compile(
    r"(?<![\w/.])((?:[A-Za-z0-9_./@-]|\([\w.-]+\)(?=/))+\.[A-Za-z0-9]{1,6}):(\d+)\b")
PROSE_CMD_STARTERS = re.compile(
    r"^\s*(ver|vease|véase|see|check|revisar|consultar|mismo|idem|igual)\b", re.I)


def profile_path(prof: str, spec_dir: Path, repo_root: Path) -> Path | None:
    """Where `profile:` is allowed to resolve, in the two shapes that are real.

    `../_profile.yml` is the documented layout — one profile in `docs/features/`
    governing every feature folder under it — so the spec dir's parent is a base in
    its own right, not an escape. Anything above those two is."""
    for base in (repo_root, spec_dir.parent):
        target = confined(base, prof)
        if target is not None and target.is_file():
            return target
    return None


class Findings:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def add(self, sev: str, where: str, what: str, fix: str, check: str) -> None:
        self.items.append({"severity": sev, "where": where, "what": what,
                           "fix": fix, "check": check})

    def count(self, sev: str) -> int:
        return sum(1 for f in self.items if f["severity"] == sev)


class Candidates:
    """A candidate is NOT a finding, and the difference is the whole design.

    A finding carries a severity because the script knows what it is: an anchor
    either resolves or it does not. A candidate is a mechanical hit on a check whose
    verdict needs a document read — a JSON fence whose keys do not match any
    contract may be an orphan, may be a downstream-injected field the doc explains
    in a note two paragraphs up, or may be nothing. The script cannot tell, and
    inventing a severity so it fits in `## Findings` would make the verdict line
    count things nobody has judged yet. A report whose count lies is worse than one
    that reports less.

    So candidates are emitted UNDER the check they belong to inside `## Requires a
    human pass`, never in `## Findings`. The reader sees the check, the caveat the
    protocol attaches to it — check 4's is literally "mechanical sweeps over-report
    here: verify each hit by eye" — and the list that caveat governs, in one place
    and in that order. A separate top-level section would split the warning from the
    thing it warns about, and the whole point of the pattern is that the human reads
    a short list instead of three whole documents.

    The saving is real either way: the LLM verifies ~10 lines instead of re-reading
    the set. It only survives if the list stays short, which is why every generator
    below is tested against the false positive it must reject before the case it
    must catch.
    """

    def __init__(self) -> None:
        self.by_check: dict[str, list[dict]] = {}

    def add(self, check: str, where: str, what: str) -> None:
        self.by_check.setdefault(check, []).append({"where": where, "what": what})

    def total(self) -> int:
        return sum(len(v) for v in self.by_check.values())


# A finding's identity across runs: what it is about, never the numbers that move
# while it stays the same problem. Each rule is a real message that changed with
# no new problem behind it.
BASELINE_NORMALIZE = (
    # check 44 carries the owner's whole value, backticks included; the finding is
    # "this citation lacks it", whatever it now is
    (re.compile(r"\(now `.*`\)(?= and this paragraph)", re.S), "(now <value>)"),
    # check 16: `blob def5678` -> `blob 8491f95` on every unrecorded edit
    (re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b"), "<blob>"),
    # counts and line numbers: `570 lines, 106KB`, `_log.md:4`, `579 lines`.
    # A number glued to a letter is an id and stays: R10, D4, AC1, v1.2
    (re.compile(r"(?<![\w.])\d+(?:\.\d+)*"), "#"),
)


def finding_fingerprint(x: dict) -> str:
    where = re.sub(r":\d+$", "", x["where"])          # `01-master-plan.md:73`
    what = x["what"]
    for rx, rep in BASELINE_NORMALIZE:
        what = rx.sub(rep, what)
    key = "\x1f".join((x["severity"], x["check"].split()[0], where, what))
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def sort_findings(f: Findings | list[dict]) -> list[dict]:
    items = f.items if isinstance(f, Findings) else f
    order = {CONTRADICTION: 0, DRIFT: 1, POLISH: 2}
    items.sort(key=lambda x: (order.get(x["severity"], 99), x.get("check", ""), x.get("where", "")))
    return items


def load_baseline(path: str | Path) -> Counter | str:
    p = Path(path)
    if not p.is_file():
        return f"--baseline: file '{path}' does not exist — generate it with --write-baseline {path}"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return f"--baseline: file '{path}' is not valid JSON — generate it with --write-baseline {path}"
    if not isinstance(data, dict) or data.get("audit_baseline") != 1:
        return f"--baseline: file '{path}' missing 'audit_baseline: 1' — generate it with --write-baseline {path}"
    findings = data.get("findings", [])
    counter = Counter(x["fingerprint"] for x in findings if isinstance(x, dict) and "fingerprint" in x)
    counter.entries = findings
    return counter


def write_baseline(f: Findings | list[dict], facts: dict, path: str | Path) -> None:
    items = f.items if isinstance(f, Findings) else f
    findings_to_write = []
    for x in items:
        fp = x.get("fingerprint") or finding_fingerprint(x)
        x["fingerprint"] = fp
        findings_to_write.append({
            "fingerprint": fp,
            "severity": x["severity"],
            "check": x["check"],
            "where": x["where"],
            "what": x["what"],
        })
    findings_to_write.sort(key=lambda x: (x["fingerprint"], x["where"]))
    feature = str(facts.get("feature") or "?")
    payload = {
        "audit_baseline": 1,
        "feature": feature,
        "findings": findings_to_write,
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    target = Path(path)
    if target.parent:
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    c_count = sum(1 for x in findings_to_write if x["severity"] == CONTRADICTION)
    if c_count > 0:
        print(f"baseline records {c_count} contradiction(s) — with --baseline they stop failing the run", file=sys.stderr)


def apply_baseline(f: Findings | list[dict], counter: Counter) -> tuple[int, int, list[dict]]:
    items = sort_findings(f)
    matched = Counter()
    for x in items:
        fp = x.get("fingerprint") or finding_fingerprint(x)
        x["fingerprint"] = fp
        if matched[fp] < counter[fp]:
            x["baseline"] = True
            matched[fp] += 1
        else:
            x["baseline"] = False

    new_cnt = sum(1 for x in items if not x["baseline"])
    base_cnt = sum(1 for x in items if x["baseline"])

    matched_left = Counter(matched)
    gone_entries = []
    for entry in getattr(counter, "entries", []):
        fp = entry.get("fingerprint")
        if matched_left[fp] > 0:
            matched_left[fp] -= 1
        else:
            gone_entries.append(entry)

    if not hasattr(counter, "entries"):
        for fp, count in counter.items():
            diff = count - matched[fp]
            if diff > 0:
                for _ in range(diff):
                    gone_entries.append({"fingerprint": fp})

    return new_cnt, base_cnt, gone_entries


# --------------------------------------------------------------------------
# loading
# --------------------------------------------------------------------------

def repo_root_for(spec_dir: Path, override: str | None) -> tuple[Path, bool]:
    """Returns the root and whether it is a REAL one. On the fallback the root is
    the spec dir itself, which is a workable base for path resolution but says
    nothing about the checkout's identity — check 15 must not read a basename off
    it and call the profile foreign."""
    if override:
        return Path(override).resolve(), True
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                             cwd=spec_dir, capture_output=True, text=True, check=True)
        return Path(out.stdout.strip()), True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return spec_dir, False


def load_facts(path: Path) -> dict:
    """Vault ingestion prepends frontmatter, making the file a TWO-document YAML
    stream; safe_load raises ComposerError on it. Take the last document."""
    text = path.read_text(encoding="utf-8")
    try:
        return yaml.safe_load(text) or {}
    except yaml.YAMLError:
        docs = [d for d in yaml.safe_load_all(text) if isinstance(d, dict)]
        if not docs:
            raise
        return docs[-1]


def yaml_error_report(path: Path, exc: Exception) -> str:
    """One line with the position, then the offending line with a caret. PyYAML's
    own message buries the mark under the parser's context; a missing comma after
    `absence: true` inside a flow mapping came back as a raw `ComposerError` with
    no usable address. The 36 checks never ran — this is what runs instead."""
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
    if mark is None:
        return f"{path.name}: not valid YAML — {problem}"
    line, col = mark.line + 1, mark.column + 1
    out = [f"{path.name}:{line}:{col}: not valid YAML — {problem}"]
    context = getattr(exc, "context", None)
    if context:
        out[0] += f" ({context})"
    try:
        src = path.read_text(encoding="utf-8").splitlines()
        out.append(f"    {line:>5} | {src[mark.line]}")
        out.append(f"          | {' ' * mark.column}^")
    except (OSError, IndexError):
        pass
    out.append("fix the syntax first — none of the checks ran")
    return "\n".join(out)


def template_keys() -> set[str]:
    if not TEMPLATE.is_file():
        return set()
    return set(yaml.safe_load(TEMPLATE.read_text(encoding="utf-8")) or {})


# --------------------------------------------------------------------------
# stage gating (protocol §Stage gating)
# --------------------------------------------------------------------------

def resolve_stage(facts: dict, spec_dir: Path) -> tuple[int, list[dict], list[dict]]:
    """-> (status rank, docs in scope, docs deferred to a later stage)."""
    status = norm(facts.get("status")) or "draft"
    rank = STATUS_RANK.get(status, 0)
    in_scope, deferred = [], []
    for entry in facts.get("docs") or []:
        if not isinstance(entry, dict):
            continue
        path = spec_dir / str(entry.get("file", ""))
        item = {"id": str(entry.get("id") or "?"), "file": str(entry.get("file", "")),
                "stage": norm(entry.get("stage")) or "draft", "path": path,
                "exists": path.is_file()}
        # In scope when its stage is reached, OR when the file exists anyway:
        # never skip a file that is on disk — that is the copy written against
        # the old plan, and it is exactly what the checks are for.
        if STATUS_RANK.get(item["stage"], 0) <= rank or item["exists"]:
            in_scope.append(item)
        else:
            deferred.append(item)
    return rank, in_scope, deferred


# --------------------------------------------------------------------------
# prose text helpers — shared by the candidate generators (checks 3, 4, 8, 13)
# --------------------------------------------------------------------------

FENCE_OPEN_RE = re.compile(r"^\s*```+\s*([A-Za-z0-9_+.-]*)\s*$")
FENCE_CLOSE_RE = re.compile(r"^\s*```+\s*$")


def iter_fences(text: str):
    """-> (opening lineno, lowercased language, body). Line numbers are 1-based and
    point at the fence marker, which is what a reader scrolls to."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = FENCE_OPEN_RE.match(lines[i])
        if not m:
            i += 1
            continue
        j = i + 1
        while j < len(lines) and not FENCE_CLOSE_RE.match(lines[j]):
            j += 1
        yield i + 1, m.group(1).lower(), "\n".join(lines[i + 1:j])
        i = j + 1


def blank_fences(text: str) -> str:
    """Fenced blocks replaced by empty lines, LINE COUNT PRESERVED so every hit
    still reports the line a reader can jump to."""
    out, inside = [], False
    for line in text.splitlines():
        if inside:
            out.append("")
            if FENCE_CLOSE_RE.match(line):
                inside = False
            continue
        if FENCE_OPEN_RE.match(line):
            inside = True
            out.append("")
            continue
        out.append(line)
    return "\n".join(out)


def blank_inline_code(text: str) -> str:
    """Inline spans blanked, length preserved. This is the guard the protocol asks
    for by name on check 4: a section number quoted AS TEXT — a defect being
    described, an example — lives in backticks, and a sweep that reads it as a
    navigation target reports the fix as the bug."""
    return re.sub(r"`[^`\n]*`", lambda m: " " * len(m.group(0)), text)


def blank_link_targets(text: str) -> str:
    """`](...)` targets blanked. A documentation URL is written as a markdown link
    with text; an endpoint the system actually calls is written bare or in
    backticks. That is the cheapest discriminator there is between the two, and
    without it every `[the fetch docs](https://developer.mozilla.org/.../API/...)`
    becomes a check 8 candidate."""
    return re.sub(r"\]\([^)\n]*\)", lambda m: " " * len(m.group(0)), text)


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------

def check_top_level_keys(facts: dict, f: Findings) -> None:
    """§1.2. Editing the registry by hand deleted `alternatives:` and silently
    reparented A1-A4 under `defects:`, which went from 9 to 13 entries. The YAML
    was valid, every datum survived, and the audit passed clean."""
    expected = template_keys()
    if not expected:
        return
    extra = sorted(set(facts) - expected)
    if extra:
        f.add(DRIFT, "_facts.yml", f"top-level keys not in the template: {extra}",
              "either they belong in templates/_facts.yml.tpl (add them) or an edit "
              "reparented entries under the wrong key",
              "19 registry shape vs template")


def check_docs_on_disk(in_scope: list[dict], deferred: list[dict], f: Findings) -> None:
    for d in in_scope:
        if not d["exists"]:
            f.add(DRIFT, f"docs[] {d['id']}",
                  f"stage `{d['stage']}` is reached but {d['file']} is not on disk",
                  "write it, or lower `status:` to the stage the set is really at",
                  "9 docs[] -> disk")
    for d in deferred:
        if d["exists"]:
            f.add(POLISH, f"docs[] {d['id']}",
                  f"{d['file']} exists but its stage `{d['stage']}` is not reached yet",
                  "someone wrote ahead of the stage, or `status:` was rolled back and "
                  "the doc was not; it is checked anyway",
                  "9 docs[] -> disk")


# Set machinery: never a `docs[]` member, and never a sibling either.
SET_MACHINERY_SUFFIXES = (".yml", ".yaml", ".html", ".json")


def registry_declared_paths(facts: dict, spec_dir: Path, repo_root: Path) -> set[Path]:
    """Every path the registry names anywhere, resolved both ways. A file the
    registry declares is inside the source-of-truth net whichever list holds it;
    check 9 is about the ones NO list names."""
    out = set()
    for key in ("docs", "related_docs", "changes"):
        for e in facts.get(key) or []:
            if not isinstance(e, dict):
                continue
            raw = e.get("file") or e.get("path")
            if not raw:
                continue
            for base in (spec_dir, repo_root):
                out.add((base / str(raw)).resolve())
    return out


def check_sibling_docs(facts: dict, spec_dir: Path, repo_root: Path,
                       f: Findings) -> None:
    """Check 9, the direction that did not exist: disk -> `docs[]`.

    `check_docs_on_disk` walks `docs[]` and asks whether each entry is on disk. The
    inverse — a file on this feature's theme that no `docs[]` entry names — was left
    to a human who has to think of globbing for it. Nobody does, because nothing in
    the report suggests the file might be there.

    An unregistered sibling is outside the source-of-truth net: `sync` does not
    propagate into it, no check compares it against the registry, and it drifts in
    silence. Real case: a `-actionables.md` said 17 where the set said 16.

    Two globs, both from the protocol: every `.md` in the spec dir, and every
    adjacent `*<slug>*.md` beside it. There is no judgment here — a file is named
    in the registry or it is not."""
    declared = registry_declared_paths(facts, spec_dir, repo_root)
    slugs = {spec_dir.name}
    feature = str(facts.get("feature") or "").strip()
    if feature:
        slugs.add(feature)

    found: set[Path] = {p.resolve() for p in spec_dir.glob("*.md")}
    for slug in slugs:
        found |= {p.resolve() for p in spec_dir.parent.glob(f"*{slug}*")
                  if p.is_file() and p.suffix == ".md"}

    for path in sorted(found):
        if path in declared:
            continue
        # `_facts.yml`, `_log.md`, `_profile.yml`: the set's own machinery, which is
        # never a docs[] member. Underscore is the convention that marks them.
        if path.name.startswith("_") or path.suffix in SET_MACHINERY_SUFFIXES:
            continue
        try:
            where = str(path.relative_to(spec_dir))
        except ValueError:
            where = str(path.relative_to(spec_dir.parent))
        f.add(DRIFT, where,
              "on this feature's theme but named by no `_facts.yml docs[]` entry",
              "an unregistered sibling drifts in silence — nothing compares it "
              "against the registry and `sync` never reaches it. Integrate it into "
              "the set, or register it with `role: legacy` (written before the set) "
              "or `role: derived` (generated from it — a PR body, release notes, a "
              "runbook)",
              "9 disk -> docs[]")


# Hosts that exist to be an example. A sweep that reports them teaches the reader
# to skim the candidate list, which costs more than the check saves.
EXAMPLE_HOST_RE = re.compile(
    r"(?:^|//|@)(?:[\w-]+\.)*(?:example\.(?:com|org|net)|example|localhost"
    r"|127\.0\.0\.1|0\.0\.0\.0|foo\.bar|tu-dominio|your-domain|<[^>]+>)\b", re.I)

# Path shapes that read as an API surface rather than a page.
API_PATH_RE = re.compile(r"/(?:api|webhook|webhooks|functions|rest|graphql|rpc"
                         r"|v\d+)(?:[/?#]|$)", re.I)

# Provider-hosted function hosts: the URL shape check 8 was written for.
FUNCTION_HOST_RE = re.compile(
    r"\.(?:supabase\.co|vercel\.app|workers\.dev|netlify\.app|run\.app|deno\.dev"
    r"|cloudfunctions\.net|azurewebsites\.net|herokuapp\.com|fly\.dev|ngrok\.io)\b",
    re.I)

URL_RE = re.compile(
    r"[a-z][a-z0-9+.-]*://[^\s`\"'<>()\[\],]+"           # any scheme, incl. deep links
    r"|(?<![\w.~/-])/(?:api|webhook|webhooks|functions|rest|graphql|rpc|v\d+)"
    r"[\w/{}:.~-]*", re.I)

# `file://` is a local path and `chrome://` is a browser page; neither is an
# interface this set owns.
NON_ENDPOINT_SCHEMES = ("file", "chrome", "about", "data", "javascript")

JSON_KEY_RE = re.compile(r'"([A-Za-z_][\w.-]*)"\s*:')
# A fence the prose introduces BY FILENAME is that file's contents, not an
# interface two sides must agree on. Doc 02 is paste-ready by design, so a set that
# creates a project ships `package.json`, three `tsconfig*.json` and its i18n
# bundles as fences — all of them shaped exactly like a payload and none of them
# addressable by anybody.
#
# Measured: 15 of 19 real check-8 candidates were this — `**`package.json`**
# (raiz):`, `**Archivo:** `mcp-server/tsconfig.json` (nuevo)`, `**Código —
# `es.json`:**`, `` `assets/i18n/en.json`, misma clave: ``. The same ~4-in-5 noise
# rate as check 13's bare `dashboard`, and the same fix: read what the sentence
# above it says the block IS.
JSON_FILE_INTRO_RE = re.compile(r"[\w./@-]+\.json\b")
# Two shapes the filename rule cannot reach, both found by running it.
#
# A manifest the prose never names: `**Ancla:** archivo nuevo` / `**Código:**` and
# then a package.json, identifiable only by what is IN it. These key sets belong to
# well-known files and to nothing a spec set would ever call an interface.
MANIFEST_SIGNATURE_KEYS = ({"compilerOptions"}, {"devDependencies"},
                           {"peerDependencies"}, {"mcpServers"}, {"workspaces"},
                           {"name", "version", "scripts"})
# A continuation: the second and later fences of one file, shown as key fragments
# (`"greeting": "Hola"`) under prose like `y en "labels":`. A fragment is
# not a payload — nothing can be diffed against it field-for-field, which is the
# only thing check 3 and check 8 do with a fence. The protocol already grants this
# to the human ("a fence can legitimately show a fragment"); this makes it
# mechanical, so the human never sees the four that come after the first.
JSON_DOCUMENT_START_RE = re.compile(r"^\s*[{\[]")
HTTP_REQUEST_LINE_RE = re.compile(
    r"^\s*(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(\S+)", re.M)


# Keys that describe a contract instead of being fields OF it. They are the
# registry's own vocabulary and can never appear in a payload, so folding them into
# the field set makes a correct fence look wrong.
#
# Motivating case, and the reason this is a constant and not a judgment call: a
# `{ fields: [a, b, c], note: "..." }` entry against a prose fence of exactly
# `{a, b, c}` — a perfect match — was reported as `missing {fields, note}`. One
# scalar `note:` sibling was enough, because the shape test below asks whether
# EVERY value is a container. The skill tells authors to write `note:` siblings
# everywhere, so the convention and the check were in direct contradiction.
#
# The name alone does not settle it, and a first attempt that assumed it did made
# the check WORSE: a plain descriptive word can also be a real column of one
# contract's payload and metadata beside another's `fields:`. Stripping by name
# everywhere turned nine false positives into thirteen different ones, reported
# as an extra field against documents that were right.
#
# What settles it is the LEVEL. Descriptive keys sit at the entry, as siblings of a
# payload container; inside a payload every key is a field. So the strip happens at
# the entry and nowhere below it — and only when the entry actually declares a
# payload container, since a flat `{id, description}` entry IS the payload and has
# no metadata level to strip.
CONTRACT_META = {"note", "notes", "description", "desc", "example", "examples",
                 "source", "owner", "owned_by", "cited_in", "auth", "basis",
                 "evidence", "validated_in"}
PAYLOAD_KEYS = {"fields", "columns", "request_body", "response_ok", "response_err",
                "request", "response", "payload", "body", "schema", "rows"}


def strip_contract_meta(node):
    """Entry-level descriptive keys of one `contracts.*` entry. Never called below
    the entry: one level down, the same word is a field name."""
    if not isinstance(node, dict):
        return node
    if not {str(k).strip().lower() for k in node} & PAYLOAD_KEYS:
        return node        # a flat payload: every key is a field
    return {k: v for k, v in node.items()
            if str(k).strip().lower() not in CONTRACT_META}


def contract_field_names(node) -> set[str]:
    """Every field NAME reachable under one `contracts.*` entry.

    Both template shapes name fields differently: `request_body: [field_a, field_b]`
    names them as list values, `response_ok: { field: type }` names them as keys. A
    scalar sitting under a dict key is the field's TYPE, never its name — folding
    those in would grow the name set until every fence matched something and the
    check reported nothing. Entry-level metadata is stripped by the caller, never
    here: at this depth the node may already be a payload, where `description` is a
    field and not a description."""
    names: set[str] = set()
    if isinstance(node, dict):
        for key, val in node.items():
            names.add(str(key))
            if isinstance(val, (dict, list)):
                names |= contract_field_names(val)
    elif isinstance(node, list):
        for val in node:
            if isinstance(val, str):
                names.add(val.strip())
            elif isinstance(val, (dict, list)):
                names |= contract_field_names(val)
    return names


def registry_container_entries(facts: dict, container: str) -> dict[str, object]:
    node = facts.get(container)
    if isinstance(node, dict):
        return {str(k): v for k, v in node.items()}
    if isinstance(node, list):
        return {str(e["id"]): e for e in node
                if isinstance(e, dict) and e.get("id")}
    return {}


def contract_keysets(facts: dict) -> dict[str, set[str]]:
    return {name: contract_field_names(strip_contract_meta(body))
            for name, body in registry_container_entries(facts, "contracts").items()}


def endpoint_strings(facts: dict) -> set[str]:
    """Every string an `endpoints.*` entry offers to be recognised by: its key, and
    every scalar under it. `endpoints: { external_get: /webhook/chat-result }` is
    the template's own example, so the value is often the path itself."""
    out: set[str] = set()
    for name, body in registry_container_entries(facts, "endpoints").items():
        out.add(name)
        for _, sub in walk(body) if isinstance(body, (dict, list)) else []:
            if isinstance(sub, str) and sub.strip():
                out.add(sub.strip())
        if isinstance(body, str) and body.strip():
            out.add(body.strip())
    return {v for v in out if len(v) >= 3}


def top_level_json_keys(body: str) -> set[str]:
    """Keys at brace depth 1 of a fenced block.

    `json.loads` is not usable here: spec fences carry `…`, trailing commas and `//`
    notes, and a block that fails to parse is not a block with no fields. Brackets do
    not count toward depth, so `[{...}]` still yields the object's own keys, and a
    nested `{"data": {"id": 1}}` yields `data` alone — a contract that declares the
    field but not its interior would otherwise report `id` as an extra field on every
    payload that has one."""
    keys: set[str] = set()
    depth, i, n = 0, 0, len(body)
    while i < n:
        ch = body[i]
        if ch == '"':
            j = i + 1
            while j < n and body[j] != '"':
                j += 2 if body[j] == "\\" else 1
            token = body[i + 1:j]
            k = j + 1
            while k < n and body[k] in " \t\r\n":
                k += 1
            if depth == 1 and k < n and body[k] == ":":
                keys.add(token)
            i = j + 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return keys


def contract_blocks(facts: dict) -> list[tuple[str, set[str]]]:
    """-> [(`contracts.chat_request.request_body`, {field, ...}), ...].

    A contract entry holds several payloads — request body, ok response, error
    response — and a fence shows ONE of them. Comparing against the entry's flattened
    field set would report every response field as missing from every request fence,
    which is a wall of noise on a correct document. So each payload is indexed
    separately and a fence is diffed against the one it actually resembles.

    A dict whose values are all containers is a set of payloads; anything else is a
    payload whose keys are field names. Both are the template's own shapes.

    Descriptive keys are stripped BEFORE that test, not only from the field set. A
    single `note:` next to `fields:` makes "every value is a container" false, so
    the entry stops being read as a set of payloads and collapses into one — which
    is how `{fields: [...], note: "..."}` came to be diffed as a payload with the
    literal fields `fields` and `note`."""
    out: list[tuple[str, set[str]]] = []

    def visit(label: str, node) -> None:
        if isinstance(node, dict) and node and all(
                isinstance(v, (dict, list)) for v in node.values()):
            for key, val in node.items():
                visit(f"{label}.{key}", val)
            return
        fields = contract_field_names(node)
        if fields:
            out.append((label, fields))

    for name, body in registry_container_entries(facts, "contracts").items():
        visit(f"contracts.{name}", strip_contract_meta(body))
    return out


# Check 13's three regex-able sub-bullets. The other five stay human, and the
# enumeration names the reason: a step that needs "judgment" cannot be detected by
# a pattern that looks for the word.
UNRESOLVED_PATH_RE = re.compile(
    r"\bpath/to/|\bruta/a/|(?<![\w/])\.\.\./[\w.-]|…/[\w.-]|"
    r"\((?:o|or) el (?:componente|archivo|módulo|hook|servicio) correspondiente\)|"
    r"\((?:or the )?(?:corresponding|appropriate) (?:component|file|module)\)", re.I)
VAGUE_ENUM_RE = re.compile(
    r"\betc\.|\bet ?cétera\b|\by similares\b|\by (?:los )?demás\b|"
    r"\banálogo a lo anterior\b|\bídem para\b|\bidem para\b|\band so on\b|"
    r"\bsimilar to the above\b", re.I)
# A step that reaches outside the checkout. The label is what tells the builder to
# stop rather than invent, and its absence is the finding.
EXTERNAL_STEP_RE = re.compile(
    r"\bdashboard\b|\bpanel de (?:control|administraci[oó]n)\b|\bDNS\b|"
    r"\bsecreto\b|\bsecret\b|\bAPI key\b|\bclave de API\b|\bconsola de \w+\b|"
    r"\bregistrar el dominio\b|\bcertificado (?:SSL|TLS)\b", re.I)
EXTERNAL_LABEL_RE = re.compile(r"\[MANUAL\]|\[OWNER EXTERNO\]|\[EXTERNAL OWNER\]")
# What separates "the Supabase dashboard" from "the Dashboard", which in most of
# these apps is a screen the app itself renders. Measured over 25 real candidates:
# 19 fired on the word `dashboard` and only 5 of the 25 named a provider — the rest
# were in-app navigation ("Navegar a la semana siguiente en el Dashboard"), a
# deliberately FAKE secret in a test ("Pegar un secret falso"), and blocking DNS
# inside a network test. A keyword cannot tell a third party's console from a route
# in this codebase; a provider name next to it can.
EXTERNAL_PROVIDER_RE = re.compile(
    r"\b(?:supabase|resend|anthropic|openai|vercel|cloudflare|sentry|stripe|github|"
    r"gitlab|firebase|aws|amazon|azure|gcp|google|expo|netlify|heroku|twilio|auth0|"
    r"clerk|posthog|datadog|mailgun|sendgrid|namecheap|godaddy|route ?53)\b|"
    r"\bconsola de \w+|\bconsole\b|\bpanel de \w+|https?://", re.I)
# "in a step". A sentence of narrative that happens to end in "etc." is not an
# instruction anybody executes, and reporting it is how a candidate list stops
# being read.
STEP_LINE_RE = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|\|)")


def check_doc02_executability(facts: dict, prose: dict[str, str],
                              in_scope: list[dict], c: Candidates) -> None:
    """Check 13, the three of its eight sub-bullets a regex can reach.

    The other five stay entirely human and the protocol's own enumeration says why:
    a symbol named but never defined, an edit with no anchor, a B.1 row worded as
    parity or negation, a persisted store with no schema, and "a step that needs a
    dashboard, DNS, a secret or **judgment**". The last one names judgment outright,
    and the four before it are each a question about whether something ELSEWHERE
    supplies what the step assumes — which is the thing a line-oriented sweep is
    structurally unable to ask.

    What is left is three shapes and their line numbers:

      unresolved paths   `path/to/`, `…/algo`, `(o el componente correspondiente)`
      vague enumeration  `etc.`, `y similares`, `análogo a lo anterior`
      external step      dashboard / DNS / secret with no `[MANUAL]` label

    Scoped to every doc whose id starts with `02` — the phases, their split halves,
    and `02e`, the test plan — which is what the check is about and what stage-gates it.

    The path sweep reads fenced blocks too — a `path/to/` inside a paste-ready
    snippet is the defect at its worst, since that is the text the builder copies.
    The other two do not: `etc.` in a code comment is not a step, and a `secret`
    identifier in a snippet is a variable name, not an instruction to go get one."""
    for entry in in_scope:
        if not entry["id"].startswith("02") or entry["file"] not in prose:
            continue
        doc = entry["file"]
        text = prose[doc]
        unqualified: list[tuple[int, str]] = []
        for lineno, line in enumerate(text.splitlines(), 1):
            hit = UNRESOLVED_PATH_RE.search(line)
            if hit:
                c.add("13", f"{doc}:{lineno}",
                      f"unresolved path: {hit.group(0).strip()!r}")
        for lineno, line in enumerate(blank_fences(text).splitlines(), 1):
            if not STEP_LINE_RE.match(line):
                continue
            hit = VAGUE_ENUM_RE.search(line)
            if hit:
                c.add("13", f"{doc}:{lineno}",
                      f"a step that enumerates by {hit.group(0).strip()!r} — the "
                      "builder has to guess the rest")
            hit = EXTERNAL_STEP_RE.search(line)
            if hit and not EXTERNAL_LABEL_RE.search(line):
                if EXTERNAL_PROVIDER_RE.search(line):
                    c.add("13", f"{doc}:{lineno}",
                          f"step reaches outside the checkout "
                          f"({hit.group(0).strip()!r}) with no `[MANUAL]` / "
                          "`[OWNER EXTERNO]` label")
                else:
                    unqualified.append((lineno, hit.group(0).strip().lower()))

        # Collapsed, not dropped. The word alone is too weak to name a line with —
        # in this corpus it was wrong four times out of five — but staying silent
        # about it would rebuild the failure `HUMAN_PASS` exists to close, one level
        # down. So the count is stated and the reader decides whether to grep.
        if unqualified:
            words = ", ".join(sorted({w for _, w in unqualified}))
            c.add("13", doc,
                  f"{len(unqualified)} step(s) name {words} with no provider and no "
                  "`[MANUAL]` label — listed as a count because the word alone does "
                  "not distinguish a third party's console from a screen this app "
                  f"renders (lines {', '.join(str(n) for n, _ in unqualified)})")


DOC_ID_SPAN_RE = re.compile(r"^0\d[a-z]?$")
SECTION_REF_RE = re.compile(r"§\s*(\d+(?:\.\d+)*[a-z]?)")
# `§1–§5` is ONE span, not two navigation targets. A reader following it opens a
# range; a sweep that reads it as two refs reports its far end as dangling.
#
# Real case: `> Las referencias a §1–§5 apuntan a `01`, las de §6–§8 a `01b`` — a
# LEGEND declaring how to read the references in the rest of the document. It
# produced four candidates and survived 48 review rounds untouched, which is as
# close to a human verdict of "not a finding" as this corpus offers.
SECTION_RANGE_RE = re.compile(
    r"§\s*\d+(?:\.\d+)*[a-z]?\s*[–—−-]\s*§?\s*\d+(?:\.\d+)*[a-z]?")
# Above this many refs on one line, the line is enumerating rather than pointing.
# Same idiom, and the same reason, as checks 26 and 30: reporting fifteen hits from
# one sentence buries every other finding in the set. Real case: a single changelog
# row (`CHANGELOG.md:14`) produced 11 of that set's 21 candidates, and the protocol
# already names its shape exempt — "a changelog clause that names the doc once and
# then enumerates what changed inside it".
REF_ENUMERATION_MIN = 3
SECTION_HEADING_RE = re.compile(r"^#{1,6}\s*(?:§\s*)?(\d+(?:\.\d+)*[a-z]?)\b", re.M)
DOC_MENTION_RE = re.compile(r"\b(?:doc|documento)\s+(0\d[a-z]?)\b", re.I)
DOC_ID_TOKEN_RE = re.compile(r"(?<![\w.])(0\d[a-z]?)(?![\w.])")
# `§3.5 de 02b` — legible to a reader, invisible to a naive sweep. The protocol
# prefers the prefix first and says so; reading it here is what keeps the
# preference from turning into a wall of false candidates.
TRAILING_DOC_RE = re.compile(r"^\s*(?:de|of|en|in|del)\s+(0\d[a-z]?)\b", re.I)


def blank_inline_code_for_refs(text: str) -> str:
    """Inline spans blanked EXCEPT a bare doc id.

    This is check 4's whole false-positive class (a): a section number quoted as
    text — a defect being described (`` fixed the cross-ref `§3.6`→`§3.5` ``) or an
    example — is not a navigation target, and a sweep that reads it as one reports
    the fix as the bug. But the protocol's own notation writes a doc prefix in
    backticks too (`` `02` §1.5 ``), so blanking every span would strip the prefix
    and silently reread every boundary-crossing ref as local — which turns the worst
    finding this check has (a ref that resolves in the WRONG file) into silence."""
    def sub(m: re.Match) -> str:
        body = m.group(0)[1:-1].strip()
        return f" {body} " if DOC_ID_SPAN_RE.match(body) else " " * len(m.group(0))
    return re.sub(r"`[^`\n]*`", sub, text)


def section_numbers(text: str) -> set[str]:
    return set(SECTION_HEADING_RE.findall(text))


def check_cross_refs(facts: dict, prose: dict[str, str], in_scope: list[dict],
                     c: Candidates) -> None:
    """Check 4, as a candidate generator — and the one where the protocol's warning
    is loudest: *"Mechanical sweeps over-report here: verify each hit by eye."*
    Candidates, never findings, and every guard below exists to keep the list short
    enough that anyone still reads it.

    Two false-positive classes are named in the protocol. (a) — a section number
    quoted as text — IS mechanizable and is stripped here along with fenced blocks.
    (b) — a changelog clause that names a doc once and then enumerates what changed
    inside it (`` `02` gained §0.3b, §1.1, §2.5 ``) — is **not**: it is narrative
    about one document, not five navigation targets, and telling the two apart means
    reading the sentence. So no attempt is made to filter it; a reader who sees the
    clause dismisses the whole group in one glance, which is cheaper than a rule
    that guesses wrong in both directions.

    Prefix binding follows the protocol exactly: a prefix does NOT distribute across
    a list, so a doc id binds only to the `§` it immediately precedes (or follows,
    in the `§3.5 de 02b` shape). Every other ref on that line is local to its own
    file — which is what makes the split-doc case detectable at all."""
    by_id = {d["id"]: d for d in in_scope}
    declared = {str(e.get("id")) for e in facts.get("docs") or []
                if isinstance(e, dict) and e.get("id")}
    sections = {d["id"]: section_numbers(prose[d["file"]])
                for d in in_scope if d["file"] in prose}
    file_to_id = {d["file"]: d["id"] for d in in_scope}

    for doc, text in prose.items():
        local_id = file_to_id.get(doc)
        swept = blank_inline_code_for_refs(blank_fences(text))
        for lineno, line in enumerate(swept.splitlines(), 1):
            for target in set(DOC_MENTION_RE.findall(line)):
                if target not in declared:
                    c.add("4", f"{doc}:{lineno}",
                          f"names doc `{target}`, which `_facts.yml docs[]` does "
                          f"not list")

            ids = [(m.start(), m.end(), m.group(1))
                   for m in DOC_ID_TOKEN_RE.finditer(line)]
            # Everything but the first member of each `§N–§M` span: one range is
            # one reference, and its far end is not a target anybody navigates to.
            spanned: set[int] = set()
            for rng in SECTION_RANGE_RE.finditer(line):
                inner = [mm.start() for mm in
                         SECTION_REF_RE.finditer(line, rng.start(), rng.end())]
                spanned.update(inner[1:])
            line_cands: list[str] = []
            for m in SECTION_REF_RE.finditer(line):
                if m.start() in spanned:
                    continue
                num = m.group(1)
                prefix = next((tok for start, end, tok in ids
                               if end <= m.start()
                               and not line[end:m.start()].strip()), None)
                if prefix is None:
                    after = TRAILING_DOC_RE.match(line[m.end():])
                    prefix = after.group(1) if after else None
                target = prefix or local_id
                if target is None:
                    continue
                if target not in declared:
                    line_cands.append(
                        f"`{target}` §{num} — `docs[]` lists no doc `{target}`")
                    continue
                if target not in sections:
                    continue        # the doc is declared but not on disk (check 9)
                if num in sections[target]:
                    continue
                elsewhere = sorted(k for k, v in sections.items()
                                   if k != target and num in v)
                if elsewhere and prefix is None:
                    # The shape the protocol calls worse than dangling: it reads as
                    # valid and sends the executor to the wrong file.
                    line_cands.append(
                        f"§{num} is unqualified, so it reads as local to "
                        f"`{target}`, where no such section exists — it resolves "
                        f"in {', '.join('`%s`' % e for e in elsewhere)} instead")
                else:
                    line_cands.append(
                        f"§{num} resolves to no heading in `{target}`"
                        + (" (its own file)" if prefix is None else ""))

            # One line, one candidate, once it is enumerating rather than pointing.
            # The refs are still named — the reader needs them to judge the clause —
            # but they arrive as one item to dismiss instead of eleven to read.
            if len(line_cands) >= REF_ENUMERATION_MIN:
                refs = ", ".join(f"§{m.group(1)}"
                                 for m in SECTION_REF_RE.finditer(line)
                                 if m.start() not in spanned)
                c.add("4", f"{doc}:{lineno}",
                      f"{len(line_cands)} unresolved section refs on one line "
                      f"({refs}) — collapsed: a line naming this many is enumerating "
                      "what changed inside a document, not pointing at it. Dismiss "
                      "the clause or read the individual refs in place")
            else:
                for what in line_cands:
                    c.add("4", f"{doc}:{lineno}", what)


def check_contract_shape(facts: dict, prose: dict[str, str], c: Candidates) -> None:
    """Check 3, as a candidate generator.

    Comparing a fence's key set against `contracts.*` is arithmetic. What is NOT
    mechanizable is the documented exception: a field the sender injects downstream,
    outside the client body, is legitimate **if a doc note explains it** — and the
    script cannot read the note. So the diff is a candidate and the note is the
    human's to find.

    The partition with check 8 is exact and neither check reports the other's cases:
    a fence sharing no field with any payload has no contract to be compared against
    and belongs to check 8 (prose-orphan); a fence that shares fields but not all of
    them belongs here; a fence that matches one payload exactly is silent in both. A
    fence the prose cites by contract id is judged here even when it shares nothing —
    it was ATTRIBUTED to that contract, which is a stronger claim than resembling it.
    """
    blocks = contract_blocks(facts)
    if not blocks:
        return
    known = set(registry_container_entries(facts, "contracts"))
    for doc, text in prose.items():
        lines = text.splitlines()
        for lineno, lang, body in iter_fences(text):
            if lang != "json":
                continue
            keys = top_level_json_keys(body)
            if not keys:
                continue
            context = "\n".join(lines[max(0, lineno - 9):lineno])
            cited = set(re.findall(r"contracts\.([A-Za-z0-9_]+)", context)) & known
            pool = ([b for b in blocks if b[0].split(".")[1] in cited]
                    if cited else blocks)
            label, fields = max(
                pool, key=lambda b: (len(keys & b[1]), -len(keys ^ b[1])))
            if not cited and not keys & fields:
                continue        # nothing to compare against — check 8's territory
            extra, missing = sorted(keys - fields), sorted(fields - keys)
            if not extra and not missing:
                continue
            detail = ", ".join(
                p for p in ("extra {%s}" % ", ".join(extra) if extra else "",
                            "missing {%s}" % ", ".join(missing) if missing else "")
                if p)
            c.add("3", f"{doc}:{lineno}", f"```json vs `{label}`: {detail}")


def check_prose_orphans(facts: dict, prose: dict[str, str], c: Candidates) -> None:
    """Check 8, as a candidate generator.

    The protocol says it plainly: "The mechanical audit is blind to contracts that
    live only in prose; this check is what surfaces them instead of relying on a
    human catching it by eye." It is also the check nobody runs, because catching it
    by eye means re-reading every document looking for something that is defined by
    NOT being in the registry — the one thing you cannot grep for directly.

    So the script greps for the inverse and hands over the short list. Two sweeps:

      fences  — every ```json / ```http block whose keys match no `contracts.*`
                entry and whose surrounding lines cite no contract by id.
      URLs    — every API-shaped URL, provider-function host, bare `/webhook/...`
                path or non-http deep-link URI with no `endpoints.*` home.

    Neither is a finding. A fence can legitimately show a fragment, an error body,
    or a third party's payload this set only reads; a URL can be a provider's
    documented callback that belongs in nobody's registry. Judging that needs the
    paragraph around it, so the script narrows and the human decides.

    Four false-positive classes are designed out, because a sweep that over-reports
    costs the reader more tokens than the check saves: example hosts, markdown link
    targets (a documentation link is written `[text](url)`; an endpoint this system
    calls is written bare or in backticks), fences in any other language, and URLs
    inside fenced blocks — the protocol scopes this sweep to PROSE, and a `curl`
    line in a bash fence is the command, not the interface."""
    keysets = contract_keysets(facts)
    all_contract_names = set(keysets)
    endpoints = endpoint_strings(facts)

    for doc, text in prose.items():
        lines = text.splitlines()
        file_fences: list[tuple[int, str]] = []

        for lineno, lang, body in iter_fences(text):
            if lang not in ("json", "http"):
                continue
            # A fence the prose attributes by id is homed whatever its keys say;
            # whether the fields still MATCH is check 3's question, not this one.
            context = "\n".join(lines[max(0, lineno - 9):lineno])
            cited = {n for n in re.findall(r"contracts\.([A-Za-z0-9_]+)", context)}
            if cited & all_contract_names or re.search(r"contracts\.\*", context):
                continue

            if lang == "http":
                target = HTTP_REQUEST_LINE_RE.search(body)
                url = target.group(1) if target else ""
                if url and any(e in url or url in e for e in endpoints):
                    continue
                if re.search(r"endpoints\.[A-Za-z0-9_]+", context):
                    continue
                c.add("8", f"{doc}:{lineno}",
                      "```http fence with no `endpoints.*` home"
                      + (f" ({url})" if url else ""))
                continue

            keys = set(JSON_KEY_RE.findall(body))
            if not keys:
                continue        # a bare array or scalar names no fields to compare
            if any(keys & names for names in keysets.values()):
                continue
            # The sentence that introduces the block says what it is. Only the
            # nearest lines count: a `.json` path mentioned a paragraph earlier is
            # about something else, and widening the window is how an exemption
            # starts swallowing the findings it was meant to sit beside.
            intro_lines = [l for l in lines[max(0, lineno - 7):lineno - 1]
                           if l.strip()][-4:]
            named = JSON_FILE_INTRO_RE.search(" ".join(intro_lines))
            if named:
                file_fences.append((lineno, f"`{named.group(0)}`"))
                continue
            if any(sig <= keys for sig in MANIFEST_SIGNATURE_KEYS):
                file_fences.append((lineno, "an unnamed manifest"))
                continue
            if not JSON_DOCUMENT_START_RE.match(body):
                file_fences.append((lineno, "a key fragment"))
                continue
            shown = ", ".join(sorted(keys)[:6])
            c.add("8", f"{doc}:{lineno}",
                  f"```json fence whose keys share nothing with any `contracts.*` "
                  f"entry: {{{shown}}}")

        # Collapsed, not dropped — the same rule as check 13's unqualified steps.
        # The signal here is stronger (a named file is not a guess), but a reader
        # who disagrees has to be able to see that the exemption fired at all.
        if file_fences:
            why = ", ".join(sorted({r for _, r in file_fences}))
            c.add("8", doc,
                  f"{len(file_fences)} ```json fence(s) read as file content rather "
                  f"than interface material — {why} — so not listed individually "
                  f"(lines {', '.join(str(n) for n, _ in file_fences)})")

        swept = blank_link_targets(blank_fences(text))
        for lineno, line in enumerate(swept.splitlines(), 1):
            if re.search(r"endpoints\.[A-Za-z0-9_]+", line):
                continue
            for raw in URL_RE.findall(line):
                url = raw.rstrip(".,;:!?)»\"'`")
                scheme = url.split("://", 1)[0].lower() if "://" in url else ""
                if scheme in NON_ENDPOINT_SCHEMES:
                    continue
                if EXAMPLE_HOST_RE.search(url):
                    continue
                if scheme in ("http", "https") and not (
                        API_PATH_RE.search(url) or FUNCTION_HOST_RE.search(url)):
                    continue        # a page or a documentation link, not an endpoint
                if any(e in url or url in e for e in endpoints):
                    continue
                c.add("8", f"{doc}:{lineno}",
                      f"URL/endpoint shape in prose with no `endpoints.*` home: {url}")


def check_basis_gates(facts: dict, f: Findings,
                      today: datetime.date | None = None) -> None:
    """Check 1b + check 14. The first half is render.py's status_gate (shared, so the
    two tools cannot disagree); the four gates and the shipped/open detector are here."""
    claims = collect_claims(facts)
    for w in status_gate(facts, claims, today):
        sev = CONTRADICTION if w.startswith("G1:") else DRIFT
        w = re.sub(r"`([^`]+)`",
                   lambda m: "`%s`" % pretty_path(facts, m.group(1)), w, count=1)
        f.add(sev, "_facts.yml", w.rstrip("."), "see references/evidence.md",
              "1b/14 basis")

    status = norm(facts.get("status"))
    by_id = {}
    for key in ("defects", "alternatives"):
        for e in facts.get(key) or []:
            if isinstance(e, dict) and e.get("id"):
                by_id[str(e["id"])] = (key, e)

    for key in ("defects", "alternatives"):
        for e in facts.get(key) or []:
            if not isinstance(e, dict):
                continue
            eid = str(e.get("id", "?"))
            where = f"{key}.{eid}"

            if norm(e.get("basis")) == "asserted" and not e.get("falsified_by"):
                pass  # already reported by status_gate
            # Absence and explicit null are not the same declaration. `log_line:
            # null` is the author saying "the emitter has to be built" — the exact
            # out this message offers; the key being absent is the author never
            # having thought about instrumentation. A blank string (`""` / `"  "`)
            # is a key put down with nothing in it, and still drifts.
            ll = e.get("log_line")
            no_emitter = ("log_line" not in e
                          or (isinstance(ll, str) and not ll.strip()))
            if (key == "defects" and norm(e.get("basis")) == "asserted"
                    and e.get("falsified_by") and no_emitter):
                f.add(DRIFT, where,
                      "`falsified_by:` names an observation with no `log_line:`",
                      "name the emitter that produces it, or `log_line: null` to say "
                      "it must be built — instrumentation is spec, not an afterthought",
                      "14 basis gates")

            if (key == "alternatives" and norm(e.get("outcome")) == "discarded"
                    and norm(e.get("basis")) == "asserted"):
                for dep in e.get("depends_on") or []:
                    target = by_id.get(str(dep), (None, {}))[1]
                    if norm(target.get("status")) == "dead":
                        f.add(CONTRADICTION, where,
                              f"discarded on `{dep}`, whose status is now `dead`",
                              "the premise died, so the discard is void — `verify` "
                              "should have flipped this to `outcome: reopened`",
                              "14 basis gates")

            # The cheap detector for the failure the four gates above still miss.
            if (status == "shipped" and norm(e.get("status")) == "open"
                    and not e.get("owned_by") and not e.get("outcome")):
                f.add(CONTRADICTION, where,
                      "still `open` in a set marked `shipped`, with no `owned_by:` "
                      "and no `outcome:`",
                      "a question the set declared closed without answering: point "
                      "`owned_by:` at where the fix lives, or write the `outcome:` — "
                      "staying open as an accepted risk is valid, staying SILENT is not",
                      "14 basis gates")


def check_declared_dependencies(facts: dict, f: Findings) -> None:
    """§4.3. An entry whose prose names another id but does not declare it in
    `depends_on:`. That arrow exists either way; undeclared, the cascade cannot run.
    Real case: F2's note said "what decides whether this matters is F3" in prose, F3
    was later measured and died, and nobody went back to F2."""
    known = set()
    for key in ("defects", "alternatives"):
        for e in facts.get(key) or []:
            if isinstance(e, dict) and e.get("id"):
                known.add(str(e["id"]))
    for key in ("defects", "alternatives"):
        for e in facts.get(key) or []:
            if not isinstance(e, dict):
                continue
            eid = str(e.get("id", "?"))
            declared = {str(x) for x in (e.get("depends_on") or [])}
            text = " ".join(str(e.get(fld, "")) for fld in TEXT_FIELDS)
            known_lower = {k.lower(): k for k in known}
            declared_lower = {d.lower() for d in declared}
            for other in re.findall(r"`([A-Za-z]\d+)`", text):
                if (other.lower() in known_lower and other.lower() != eid.lower()
                        and other.lower() not in declared_lower):
                    f.add(DRIFT, f"{key}.{eid}",
                          f"names `{other}` in its prose but does not declare it in "
                          "`depends_on:`",
                          f"add `depends_on: [{other}]` — when {other} dies or changes "
                          "basis, nothing can find this entry to revisit it",
                          "25 declared dependencies")


def check_changes_vocabulary(facts: dict, f: Findings) -> None:
    """§2.1. A deferral with no reopen condition is not deferred, it is abandoned."""
    required = {"deferred": ("reopens_when", "deferred_because"),
                "moved_out": ("moved_to",),
                "pending": ("transferred_from",)}
    for idx, e in enumerate(facts.get("changes") or []):
        if not isinstance(e, dict):
            continue
        cid = str(e.get("id") or e.get("file") or f"[{idx}]")
        kind = norm(e.get("kind")) or None
        if kind is None:
            f.add(DRIFT, f"changes.{cid}", "no `kind:`",
                  "planned | deferred | moved_out | pending — an unclassified change "
                  "is an undecided one, and `implement` refuses to run on it",
                  "23 changes[] lifecycle")
            continue
        # "the daily peak passes ~200 distinct users. Today: 5" is a condition.
        # "when traffic grows" is an opinion, and reopening on an opinion never
        # happens. Without the number the discussion is one view against another.
        if kind == "deferred" and e.get("reopens_when") \
                and not re.search(r"\d", str(e["reopens_when"])):
            f.add(DRIFT, f"changes.{cid}",
                  "`reopens_when:` states no measured value",
                  "name the number that reopens it and today's number beside it — "
                  "a threshold with no measurement is an opinion, and nothing "
                  "reopens on an opinion",
                  "23 changes[] lifecycle")
        for field in required.get(kind, ()):
            if not e.get(field):
                f.add(DRIFT, f"changes.{cid}",
                      f"`kind: {kind}` with no `{field}:`",
                      "a deferral with no reopen condition is a change abandoned with "
                      "better wording" if field == "reopens_when"
                      else f"state `{field}:`",
                      "23 changes[] lifecycle")


# `""` is a plain-string criterion, which reads as `written`.
ACCEPTANCE_STATUSES = {"", "written", "executed", "approved", "retired"}
ATTEMPT_OUTCOMES = {"aborted_no_conditions", "failed", "passed"}


def normalize_acceptance(facts: dict) -> list[dict]:
    """A plain string is still a valid criterion and reads as `status: written`,
    so sets written before the field existed keep auditing."""
    out = []
    for i, e in enumerate(facts.get("acceptance") or []):
        if isinstance(e, dict):
            out.append({"id": str(e.get("id") or f"[{i}]"),
                        "item": str(e.get("item") or e.get("claim") or ""),
                        "status": norm(e.get("status")),
                        "verified_on": e.get("verified_on"),
                        "retired_on": e.get("retired_on"),
                        "retired_because": e.get("retired_because"),
                        "closes": e.get("closes"),
                        "attempts": e.get("attempts")})
        else:
            out.append({"id": f"[{i}]", "item": str(e), "status": "", "verified_on": None,
                        "retired_on": None, "retired_because": None,
                        "closes": None, "attempts": None})
    return out


def check_acceptance_state(facts: dict, status_rank: int, f: Findings) -> None:
    """§2.4 + §4.2. `acceptance[]` is the contract; `_log.md` is narrative. A set
    was marked `shipped` holding two criteria nothing could satisfy — one of them
    annotated "this is THE test of the set" — because the decision that killed them
    was recorded in the log and never propagated to the contract. The audit passed
    clean: no check compared acceptance[] against reality. This is that check.

    `status: retired` is the way out that does not destroy the record. Before it
    existed the only way to stop a dead criterion from blocking `shipped` was to
    delete it, and deleting it broke every citation of it. Real case: retiring AC6,
    AC12 and AC13 of one research set meant removing them from the registry and
    rewriting their mentions in docs 01 and 02 by hand, so they would not dangle.

    `attempts[]` records blocked runs on the criterion (e.g. no live event available)
    without flipping its status, and `closes:` links it to the defect whose accepted
    risk this criterion settles. Real case: AC23 could not run because no live event
    was available; the author had nowhere to record the attempt and wrote
    `limits.ac23_attempt_2026_10_12`, which nothing reads."""
    items = normalize_acceptance(facts)
    defects_list = facts.get("defects") or []
    defects_by_id = {str(d.get("id")): d for d in defects_list if isinstance(d, dict) and d.get("id")}

    # Validate closes: and attempts[] across all criteria (even retired ones)
    for e in items:
        label = f"acceptance.{e['id']}"
        closes = e.get("closes")
        if closes is not None:
            closes_str = str(closes).strip()
            if closes_str not in defects_by_id:
                f.add(DRIFT, label,
                      f"`closes: {closes_str}` does not match any defects[] id",
                      "`closes:` must name an existing `defects[]` id whose `accepted:` "
                      "risk this criterion settles",
                      "26 acceptance state")
            else:
                target_defect = defects_by_id[closes_str]
                if not target_defect.get("accepted"):
                    f.add(POLISH, label,
                          f"`closes: {closes_str}` closes a defect that carries no accepted risk",
                          "`closes:` is for criteria that settle an `accepted:` risk; "
                          f"defects.{closes_str} has no `accepted:` block",
                          "26 acceptance state")

        attempts = e.get("attempts")
        if attempts is not None:
            if not isinstance(attempts, list):
                f.add(DRIFT, label, "`attempts:` must be a list of dicts",
                      "record attempts as a list of `{date, outcome, ...}` entries",
                      "26 acceptance state")
            else:
                prev_date = None
                for idx, att in enumerate(attempts):
                    if not isinstance(att, dict):
                        f.add(DRIFT, label, f"attempts[{idx}] must be a dict",
                              "record each attempt as a dict with date and outcome",
                              "26 acceptance state")
                        continue
                    d_val = to_date(att.get("date"))
                    if d_val is None:
                        f.add(DRIFT, label,
                              f"attempts[{idx}] date `{att.get('date')}` is not a valid ISO date",
                              "use YYYY-MM-DD for attempt date",
                              "26 acceptance state")
                    outcome = norm(att.get("outcome"))
                    if outcome not in ATTEMPT_OUTCOMES:
                        f.add(DRIFT, label,
                              f"attempts[{idx}] outcome `{att.get('outcome')}` is not valid",
                              "use aborted_no_conditions | failed | passed",
                              "26 acceptance state")
                    elif outcome == "aborted_no_conditions" or outcome.startswith("aborted"):
                        if not att.get("aborted_because"):
                            f.add(DRIFT, label,
                                  f"attempts[{idx}] `outcome: {outcome}` with no `aborted_because:`",
                                  "name the missing precondition in `aborted_because:`",
                                  "26 acceptance state")

                    if d_val is not None:
                        if prev_date is not None and d_val < prev_date:
                            f.add(DRIFT, label,
                                  f"attempt on `{d_val}` listed after `{prev_date}` but older than it",
                                  "`attempts[]` is OLDEST first — append new attempts at the end",
                                  "26 acceptance state")
                        prev_date = d_val

                # status: approved with a last attempt aborted_no_conditions and no verified_on after it -> DRIFT
                if norm(e.get("status")) == "approved" and attempts:
                    last_att = attempts[-1]
                    if isinstance(last_att, dict) and norm(last_att.get("outcome")) == "aborted_no_conditions":
                        last_d = to_date(last_att.get("date"))
                        ver_d = to_date(e.get("verified_on"))
                        if ver_d is None or (last_d is not None and ver_d <= last_d):
                            f.add(DRIFT, label,
                                  "`status: approved` but last attempt was aborted with no verified_on after it",
                                  "an aborted attempt leaves the criterion unverified; "
                                  "run it and record `verified_on:` with a date after the aborted attempt, "
                                  "or do not approve",
                                  "26 acceptance state")

    # Checked at every stage: a retirement is a decision, and a decision with no
    # date and no reason is the kind nobody can revisit.
    for e in items:
        if e["status"] != "retired":
            continue
        missing = [k for k in ("retired_on", "retired_because") if not e[k]]
        if missing:
            f.add(DRIFT, f"acceptance.{e['id']}",
                  f"`status: retired` with no {' / '.join(f'`{k}:`' for k in missing)}",
                  "a retirement is a decision: when, and why the criterion stopped "
                  "being reachable or relevant — otherwise it reads as a criterion "
                  "somebody gave up on",
                  "26 acceptance state")
    items = [e for e in items if e["status"] != "retired"]

    # An unknown value used to match no branch below and pass `shipped` in silence —
    # the fail-open gate the enum rule exists to stop. Real case: a shipped research
    # set carried `status: verified` on four criteria; the word reads like
    # `approved` and meant nothing to the audit. Not guessed into either: reported,
    # at every stage, and as a CONTRADICTION once the set claims `shipped`, because
    # then the contract cannot say whether the criterion was met.
    shipped = status_rank >= STATUS_RANK["shipped"]
    unknown = [e for e in items if e["status"] not in ACCEPTANCE_STATUSES]
    for e in unknown:
        f.add(CONTRADICTION if shipped else DRIFT, f"acceptance.{e['id']}",
              f"`status: {e['status']}` is not a criterion state"
              + (" — the set is `shipped` and this one reads as neither verified "
                 "nor retired" if shipped else ""),
              "use written | executed | approved | retired; if it ran and passed, "
              "`approved` with `verified_on:`",
              "26 acceptance state")
    items = [e for e in items if e not in unknown]
    if not shipped:
        return
    if not items:
        return

    # A set that predates the field has NO criterion carrying a status. Reporting
    # each one is a wall of identical findings that buries the other contradictions
    # in the same set — the failure this protocol names one level up. Collapse it
    # into one, and say plainly that it is an adoption gap.
    # A set where SOME criteria carry a status and others do not is a different
    # thing entirely: somebody adopted the field and skipped items. Report those
    # one by one, because each is a specific criterion nobody verified.
    if all(e["status"] == "" for e in items):
        f.add(CONTRADICTION, "acceptance[]",
              f"the set is `shipped` and none of its {len(items)} criteria carry a "
              "`status:` — nothing records whether any of them was ever verified",
              "adopt `status: written|executed|approved` per criterion and fill it "
              "from what actually ran. Until then the set's own contract cannot say "
              "whether it was met, which is how one shipped holding two criteria "
              "nothing could satisfy",
              "26 acceptance state")
        return

    for e in items:
        label = f"acceptance.{e['id']}"
        detail = f": {e['item'][:60]!r}" if e["item"] else ""
        if e["status"] in ("", "written"):
            f.add(CONTRADICTION, label,
                  f"the set is `shipped` but this criterion was never verified"
                  f" (status {e['status'] or 'absent'}){detail}",
                  "run it and record `status: executed|approved` with its date — or, "
                  "if a trimmed scope made it unreachable, rewrite it against the "
                  "substitute mechanism or retire it (`status: retired` + "
                  "`retired_on:` + `retired_because:`)",
                  "26 acceptance state")
        elif e["status"] == "executed":
            f.add(DRIFT, label,
                  f"`shipped` with this criterion executed but not approved{detail}",
                  "someone ran it; nobody signed it off",
                  "26 acceptance state")
        elif e["status"] == "approved" and not e["verified_on"]:
            f.add(DRIFT, label, "`approved` with no date",
                  "`verified_on:` — an approval with no date cannot be checked for "
                  "staleness. (Never name this field `on:`: YAML 1.1 reads it as "
                  "the boolean True and the value silently lands under a key "
                  "nothing reads.)",
                  "26 acceptance state")



def check_dead_dependency_cascade(facts: dict, f: Findings) -> None:
    """§4.3. `verify` already reopens a discarded `alternatives[]` entry whose
    premise died. The other half — and the more common one — was missing: an entry
    whose open question was ANSWERED by the death of its dependency, which nobody
    goes back to.

    F2 depended on F3. A later round measured F3 and left it `dead` — a clean round,
    with evidence. Nobody returned to F2: its note still said "lo NO MEDIDO" about
    something measured hours earlier. The set shipped and the audit passed clean.
    Staying `open` is a perfectly valid answer; staying open with no `outcome:` is
    a question the set declared closed without answering."""
    entries = {}
    for key in ("defects", "alternatives"):
        for e in facts.get(key) or []:
            if isinstance(e, dict) and e.get("id"):
                entries[str(e["id"])] = (key, e)
    for eid, (key, e) in entries.items():
        if norm(e.get("status")) != "open" or e.get("outcome"):
            continue
        for dep in e.get("depends_on") or []:
            target = entries.get(str(dep), (None, {}))[1]
            if norm(target.get("status")) == "dead":
                f.add(DRIFT, f"{key}.{eid}",
                      f"still `open` with no `outcome:`, but `{dep}` — which it "
                      "depends on — is now `dead`",
                      f"the question this entry was waiting on has an answer: write "
                      f"the `outcome:` it now has. Remaining open as an accepted risk "
                      f"is fine, and is itself an outcome worth stating",
                      "27 dead-dependency cascade")
                break


def check_changes_decision_cascade(facts: dict, f: Findings) -> None:
    """§2.2. A `changes[]` entry can rest on a `decisions.*` premise the same way a
    `defects[]` entry rests on another id — but a decision has no `status: dead` to
    cascade from, because the registry's own convention is to edit `what:` in place
    rather than mint a new key. `revised_on:` is the signal that mutation happened;
    a `changes[]` entry that named the decision in `depends_on:` and was never
    `reviewed_on:` since is check 27's blind spot, one field over.

    Real case: a changes[] entry kept pointing at a directory a later decision had
    retired. Nothing in the registry connected the two, so it rode through
    `implement` unchallenged."""
    decisions = facts.get("decisions")
    decisions = decisions if isinstance(decisions, dict) else {}
    for idx, e in enumerate(facts.get("changes") or []):
        if not isinstance(e, dict):
            continue
        cid = str(e.get("id") or e.get("file") or f"[{idx}]")
        reviewed = e.get("reviewed_on")
        for dep in e.get("depends_on") or []:
            key = str(dep)
            key = key.split(".", 1)[1] if key.startswith("decisions.") else key
            dec = decisions.get(key)
            if not isinstance(dec, dict):
                continue
            revised = dec.get("revised_on")
            if not revised:
                continue
            if not reviewed or str(reviewed) < str(revised):
                stale = ("no `reviewed_on:`" if not reviewed
                         else f"`reviewed_on: {reviewed}`, before the revision")
                f.add(DRIFT, f"changes.{cid}",
                      f"depends on `decisions.{key}`, revised {revised}, with {stale}",
                      "confirm `file:` and `kind:` still hold against the revised "
                      f"decision, then set `reviewed_on: {revised}` or later",
                      "34 changes[] dependency on a revised decision")


class WorkTree:
    """The checkout as it is on disk. The default, and what every check compared
    against until a set was audited from a checkout on another branch."""
    label = None

    def __init__(self, root: Path, spec_dir: Path | None = None) -> None:
        self.root = root
        self.spec_dir = spec_dir

    def is_file(self, target: Path) -> bool:
        return target.is_file()

    def exists(self, target: Path) -> bool:
        return target.exists()

    def line_count(self, target: Path) -> int:
        return sum(1 for _ in target.open(encoding="utf-8", errors="ignore"))

    def read_text(self, target: Path) -> str:
        return target.read_text(encoding="utf-8", errors="ignore")

    def glob(self, pattern: str) -> set[str]:
        """Repo-relative files `pattern` selects (check 38's `source_tree.globs`)."""
        root = self.root.resolve()
        files: set[str] = set()
        for p in self.root.glob(pattern):
            if p.is_file():
                try:
                    files.add(p.resolve().relative_to(root).as_posix())
                except ValueError:
                    continue      # a symlink out of the checkout is not ours to read
        return files

    def names(self) -> dict[str, list[str]]:
        return name_index(self.root)


_FALLBACK = object()


class GitTree(WorkTree):
    """The tree at `tracking.branch` (or `tracking.shipped_in`, once shipped) when
    the checkout is on something else.

    Real case: a set was audited from a `multiview` checkout while its code lived
    on the branch the registry names. Checks 18 and 20 resolved every path against
    the working tree and reported two `CONTRADICTION`s — a test file "does not
    exist" — for the whole session. The file existed on the branch the set was
    about. `git cat-file -e <ref>:<path>` settles it without checking out anything.

    The set's own files are read from disk regardless: a spec dir is often
    gitignored, or edited on this branch while the code sits on another, and the
    registry being audited IS the one on disk. So is anything the checkout does
    not track — an ignored `node_modules/` file a bare anchor points into, an
    untracked plan — because a file no branch carries is not on one branch rather
    than another. Only a path TRACKED here and absent from the ref is missing at
    the ref. Measured on four real sets: the three findings this rule removes were
    a patch directory, an untracked `docs/plans/` file and an anchor into
    `node_modules/`, and none of them was about the branch."""

    def __init__(self, root: Path, ref: str, sha: str, spec_dir: Path) -> None:
        super().__init__(root, spec_dir)
        self.ref, self.sha = ref, sha
        self.label = f"{ref}@{sha[:7]}"
        self._names: dict[str, list[str]] | None = None
        self._paths: set[str] | None = None
        self._dirs: set[str] | None = None
        self._tracked: set[str] | None = None
        self._disk: dict[str, list[str]] | None = None
        self._batch: subprocess.Popen | None = None
        self._blobs: dict[str, bytes | None] = {}

    def _show(self, rel: str) -> bytes | None:
        """`git show <ref>:<rel>` bytes, or None when git fails. One long-lived
        `git cat-file --batch` answers every path (119 forks measured ~2.1 s on a real
        307 KB set), cached by path. Anything that is not a plain blob, or a path git's
        line protocol cannot carry, goes through `git show` so the bytes never differ."""
        if rel in self._blobs:
            return self._blobs[rel]
        data = self._cat_file(rel)
        if data is _FALLBACK:
            out = subprocess.run(["git", "show", f"{self.ref}:{rel}"], cwd=self.root,
                                 capture_output=True)
            data = out.stdout if out.returncode == 0 else None
        self._blobs[rel] = data
        return data

    def _cat_file(self, rel: str):
        if "\n" in rel or "\r" in rel or slow_path():
            return _FALLBACK
        try:
            if self._batch is None:
                self._batch = subprocess.Popen(
                    ["git", "cat-file", "--batch"], cwd=self.root,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL)
                atexit.register(self.close)
            proc = self._batch
            proc.stdin.write(f"{self.ref}:{rel}\n".encode("utf-8"))
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) == 2 and header[1] in (b"missing", b"ambiguous"):
                return None
            if len(header) != 3 or header[1] != b"blob":
                # a tree or a submodule: git show prints something else; and the
                # object body (if any) must still be drained to keep the stream aligned
                if len(header) == 3 and header[2].isdigit():
                    proc.stdout.read(int(header[2]) + 1)
                return _FALLBACK
            size = int(header[2])
            body = proc.stdout.read(size)
            proc.stdout.read(1)  # the newline git appends
            return body
        except (OSError, ValueError):
            self.close()
            return _FALLBACK

    def close(self) -> None:
        proc, self._batch = self._batch, None
        if proc is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    def _tracked_here(self) -> set[str]:
        if self._tracked is None:
            out = subprocess.run(["git", "ls-files"], cwd=self.root,
                                 capture_output=True, text=True)
            self._tracked = set(out.stdout.splitlines()) if out.returncode == 0 else set()
        return self._tracked

    def _from_disk(self, target: Path) -> bool:
        """A path the checkout has on disk and does not track belongs to no branch."""
        rel = self._rel(target)
        if rel is None or not target.exists():
            return False
        tracked = self._tracked_here()
        return rel not in tracked and not any(t.startswith(rel + "/") for t in tracked)

    def _rel(self, target: Path) -> str | None:
        try:
            return target.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return None

    def _ours(self, target: Path) -> bool:
        return self.spec_dir is not None and \
            self.spec_dir.resolve() in target.resolve().parents

    def _listing(self) -> set[str]:
        if self._paths is None:
            out = subprocess.run(["git", "ls-tree", "-r", "--name-only", self.ref],
                                 cwd=self.root, capture_output=True, text=True)
            self._paths = set(out.stdout.splitlines()) if out.returncode == 0 else set()
        return self._paths

    def is_file(self, target: Path) -> bool:
        if self._ours(target) or self._from_disk(target):
            return target.is_file()
        rel = self._rel(target)
        return rel is not None and rel in self._listing()

    def exists(self, target: Path) -> bool:
        """File or directory — check 20 declares both."""
        if self._ours(target) or self._from_disk(target):
            return target.exists()
        rel = self._rel(target)
        if rel is None:
            return False
        if self._dirs is None:
            self._dirs = set()
            for path in self._listing():
                parts = path.split("/")
                for depth in range(1, len(parts)):
                    self._dirs.add("/".join(parts[:depth]))
        return rel in self._listing() or rel in self._dirs

    def line_count(self, target: Path) -> int:
        if self._ours(target) or self._from_disk(target):
            return super().line_count(target)
        data = self._show(str(self._rel(target)))
        return data.count(b"\n") if data is not None else 0

    def read_text(self, target: Path) -> str:
        if self._ours(target) or self._from_disk(target):
            return super().read_text(target)
        data = self._show(str(self._rel(target)))
        return data.decode("utf-8", errors="ignore") if data is not None else ""

    def glob(self, pattern: str) -> set[str]:
        """The ref's files matching the pattern, plus the checkout's untracked ones
        that match — a file on disk no branch carries is still a file the set may
        have left out of `changes[]`."""
        files = {rel for rel in self._listing() if fnmatch_path(rel, pattern)}
        files |= {rel for rel in super().glob(pattern)
                  if self._from_disk(self.root / rel)}
        return files

    def names(self) -> dict[str, list[str]]:
        if self._names is None:
            index: dict[str, list[str]] = {}
            for rel in self._listing():
                parts = rel.split("/")
                for depth in range(len(parts)):
                    index.setdefault(parts[depth], []).append(
                        str(self.root / "/".join(parts[:depth + 1])))
            for name in index:
                index[name] = sorted(set(index[name]))
            self._names = _UntrackedFallback(index, self)
        return self._names


class _UntrackedFallback(dict):
    """`names()` for a GitTree: the ref's paths, and — only for a name the ref does
    not carry at all — the checkout's untracked and ignored paths of that name. The
    disk walk is the expensive one (2s with `node_modules`), so it runs once and
    only if some bare anchor needs it."""

    def __init__(self, index: dict[str, list[str]], tree: "GitTree") -> None:
        super().__init__(index)
        self._tree = tree

    def get(self, name, default=None):
        hit = super().get(name)
        if hit:
            return hit
        tree = self._tree
        if tree._disk is None:
            tree._disk = name_index(tree.root)
        found = [p for p in tree._disk.get(name, ())
                 if tree._from_disk(Path(p))]
        return found or default


def _git(root: Path, *args: str) -> str | None:
    out = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else None


def worktree_main_name(repo_root: Path) -> str | None:
    """The main checkout's folder name when `repo_root` is a LINKED worktree, else None.

    `git rev-parse --show-toplevel` in a worktree is the worktree's own folder, named
    whatever `git worktree add` was given; the repository's name lives in the shared
    git dir. Only asked of a real toplevel: the tests point `--repo-root` at fixture
    dirs inside feature-spec, where git would answer for feature-spec instead."""
    toplevel = _git(repo_root, "rev-parse", "--show-toplevel")
    if not toplevel:
        return None
    try:
        if Path(toplevel).resolve() != repo_root.resolve():
            return None
    except (OSError, ValueError):
        return None
    git_dir_raw = _git(repo_root, "rev-parse", "--git-dir")
    common_raw = _git(repo_root, "rev-parse", "--git-common-dir")
    if not git_dir_raw or not common_raw:
        return None
    git_dir = (repo_root / git_dir_raw).resolve()
    common = (repo_root / common_raw).resolve()
    if git_dir == common:
        return None
    if common.name == ".git":
        return common.parent.name
    return common.name.removesuffix(".git")


def spec_tree(facts: dict, spec_dir: Path, repo_root: Path,
              root_is_real: bool) -> tuple[WorkTree, str | None]:
    """-> (the tree checks 18 and 20 resolve against, the checkout's own label).

    The registry says where its code lives: `tracking.branch` while the work is
    open, `tracking.shipped_in` once `status: shipped`. When that ref resolves and
    points at a commit other than HEAD's, paths are read from the ref. When it is
    HEAD's commit, or the ref does not exist here, or there is no repo, the working
    tree is what there is — and `check_tracking` already reports a branch that does
    not exist."""
    work = WorkTree(repo_root, spec_dir)
    if not root_is_real or _git(repo_root, "rev-parse", "--git-dir") is None:
        return work, None
    head = _git(repo_root, "rev-parse", "HEAD")
    branch = _git(repo_root, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
    here = f"{branch}@{head[:7]}" if head else branch
    tracking = facts.get("tracking") if isinstance(facts.get("tracking"), dict) else {}
    wanted: list[str] = []
    if norm(facts.get("status")) == "shipped" and tracking.get("shipped_in"):
        tag = str(tracking["shipped_in"]).strip()
        wanted += [f"refs/tags/{tag}", tag]
    if tracking.get("branch"):
        b = str(tracking["branch"]).strip()
        wanted += [f"refs/heads/{b}", f"refs/remotes/origin/{b}"]
    for ref in wanted:
        sha = _git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if not sha:
            continue
        if sha == head:
            return work, here
        short = re.sub(r"^refs/(?:heads|tags|remotes)/", "", ref)
        return GitTree(repo_root, short, sha, spec_dir), here
    return work, here


def check_file_existence(facts: dict, repo_root: Path, status_rank: int,
                         f: Findings, tree: WorkTree | None = None) -> None:
    """§1.3. Registry-declared paths must resolve. Two documented exceptions:
    `where: external` (a cron job, a dashboard setting — no file here), and a
    `changes[]` file the set has not created yet, which is only a finding once the
    set claims to be implementing.

    Paths resolve against `tree` — the working tree, or the branch the registry
    names when the checkout is on another one (`spec_tree`)."""
    tree = tree or WorkTree(repo_root)
    adopted = any(isinstance(e, dict) and e.get("built_on")
                  for e in facts.get("changes") or [])
    for key in ("changes", "related_docs"):
        for e in facts.get(key) or []:
            if not isinstance(e, dict):
                continue
            raw = e.get("file") or e.get("path")
            if not raw:
                continue
            if norm(e.get("where")) == "external":
                continue
            if key == "changes" and norm(e.get("kind")) in ("deferred", "moved_out"):
                continue  # decided not to build it — the file is absent by design
            if key == "changes" and status_rank < STATUS_RANK["implementing"]:
                continue  # a file this set will create legitimately isn't there yet
            if key == "changes" and adopted and status_rank < STATUS_RANK["shipped"] \
                    and norm(e.get("kind")) == "planned" and e.get("built_on") is None:
                # `built_on:` says what landed; an undated entry of a later phase
                # is a file this set has not created YET. Real case: 4 entries
                # built, 13 CONTRADICTIONs for new files of phases not run (#54).
                continue
            target = confined(repo_root, str(raw))
            if target is None:
                f.add(DRIFT, f"{key}.{e.get('id', raw)}",
                      f"declares `{raw}`, which resolves outside {repo_root.name}/",
                      "a registry path is opened by whoever audits the set — keep it "
                      "inside the checkout, or mark it `where: external`",
                      "20 declared paths exist")
                continue
            if tree.exists(target):
                continue
            where_ = f"{repo_root.name}/" + (f" at `{tree.label}`" if tree.label else "")
            f.add(CONTRADICTION, f"{key}.{e.get('id', raw)}",
                  f"declares `{raw}`, which does not exist under {where_}",
                  "fix the path, or mark it `where: external` if it has no file in "
                  "this repo",
                  "20 declared paths exist")


def name_index(repo_root: Path) -> dict[str, list[str]]:
    """Every file and directory under the root, by name, from ONE walk.

    A bare anchor is resolved by looking its name up across the whole checkout, and
    that used to be an `rglob` per anchor. Real case: a React Native monorepo with
    `node_modules` on disk and 207 bare anchors across one set walked 7,000
    directories 207 times — 44 of the audit's 44.4 seconds. Nothing is pruned: the
    count of files carrying a name is part of the finding, and `index.ts` being
    unique outside `node_modules` does not make it an address."""
    index: dict[str, list[str]] = {}
    for base, dirs, files in os.walk(repo_root):
        for name in dirs + files:
            index.setdefault(name, []).append(os.path.join(base, name))
    return index


def check_anchors(facts: dict, prose: dict[str, str], repo_root: Path,
                  f: Findings, tree: WorkTree | None = None) -> None:
    """§1.1, the most frequent finding of all. Check 13 verifies an edit HAS an
    anchor; nothing verified that the anchor RESOLVES. In one set, five anchors had
    been moved by the author's own later edits inside the same session, and a sibling
    set carried eight bare `index.ts:18` with no path at all.

    `_log.md` is excluded: it is append-only history recording what was true then,
    and its anchors are never corrected.

    Files are looked up in `tree` — the branch the registry names when the checkout
    is on another one, else the working tree (`spec_tree`)."""
    tree = tree or WorkTree(repo_root)
    at = f" at `{tree.label}`" if tree.label else ""
    sources = {"_facts.yml": yaml.safe_dump(facts, allow_unicode=True)}
    sources.update(prose)
    by_name: dict[str, list[str]] | None = None
    for src, text in sources.items():
        if src == "_log.md":
            continue
        for path_str, line_str in sorted(set(ANCHOR_RE.findall(text))):
            line = int(line_str)
            if "/" in path_str:
                target = confined(repo_root, path_str)
                if target is None:
                    f.add(DRIFT, src,
                          f"anchor `{path_str}:{line}` resolves outside "
                          f"{repo_root.name}/",
                          "anchors resolve from the repo root and stay under it; a "
                          "`../` here points the audit at a file outside the checkout",
                          "18 anchors resolve")
                    continue
            else:
                if by_name is None:
                    by_name = tree.names()
                matches = [Path(p) for p in by_name.get(path_str, ())]
                if len(matches) != 1:
                    f.add(DRIFT, src,
                          f"bare anchor `{path_str}:{line}` with no path "
                          f"({len(matches)} files carry that name)",
                          "anchors resolve from the repo root — write the full path",
                          "18 anchors resolve")
                    continue
                target = matches[0]
            if not tree.is_file(target):
                f.add(CONTRADICTION, src,
                      f"anchor `{path_str}:{line}` — file missing{at}",
                      "the file moved or was renamed; re-anchor",
                      "18 anchors resolve")
                continue
            total = tree.line_count(target)
            if line > total:
                f.add(CONTRADICTION, src,
                      f"anchor `{path_str}:{line}` is past end of file "
                      f"({total} lines{at})",
                      "a later edit moved it — re-anchor against the current tree",
                      "18 anchors resolve")


def registry_ids(facts: dict) -> dict[str, str]:
    ids: dict[str, str] = {}
    for key in ID_CONTAINERS:
        node = facts.get(key)
        if isinstance(node, dict):
            ids.update({str(k): key for k in node})
        elif isinstance(node, list):
            for e in node:
                if isinstance(e, dict) and e.get("id"):
                    ids[str(e["id"])] = key
    return ids


def entry_values(facts: dict, container: str, name: str) -> list[str]:
    """Every scalar under one registry entry that is distinctive enough to look for
    in prose. Short values and pure structure are skipped: matching on `open` or `3`
    would make the orphan check pass for everything."""
    node = facts.get(container)
    entry = None
    if isinstance(node, dict):
        entry = node.get(name)
    elif isinstance(node, list):
        entry = next((e for e in node
                      if isinstance(e, dict) and str(e.get("id")) == name), None)
    if entry is None:
        return []
    out = []
    for path, sub in walk(entry):
        if isinstance(sub, (dict, list)) or sub is None or isinstance(sub, bool):
            continue
        tail = path.rsplit(".", 1)[-1].split("[")[0]
        if tail in ("id", "basis", "status", "role", "kind", "where", "outcome", "how"):
            continue
        # Same thresholds render.py uses to decide what is worth tracing into
        # prose: numbers below 10 and very short strings match everywhere.
        if isinstance(sub, (int, float)):
            if abs(sub) >= 10:
                out.append(str(sub))
        elif len(str(sub).strip()) >= 4:
            out.append(str(sub).strip())
    return out


_FOLDS_TO_ASCII = re.compile("[\u212a\u017f\u0130]")


def check_orphan_and_dangling_ids(facts: dict, prose: dict[str, str],
                                  f: Findings) -> None:
    """§1.4 (registry -> prose) and §2.2 (prose -> registry).

    Cross-set references are legitimate and are excluded: a line that qualifies the
    citation with the owning set's slug (`` `chat-document-upload` defects.D4 ``) is
    not a dangling ref. A local mirror id is never the answer — that is how a `D4_ajeno`
    had to be renamed across four files when the owner changed."""
    ids = registry_ids(facts)
    by_lower = {k.lower(): v for k, v in ids.items()}
    slug = str(facts.get("feature") or "")
    body = "\n".join(prose.values())
    # `(?<!\w)name\b` with re.I, asked of every id against the whole prose, was the
    # biggest cost left on a 300 KB set (7 s of 11). For a plain `\w` ASCII name it
    # asks "is `name` a whole \w-run of the text, ignoring case", which a set of the
    # text's lowered runs answers at once. Three characters fold to an ASCII letter
    # under re.I without lowering to it (U+212A, U+017F, U+0130): a body carrying one
    # keeps the regex, so the two paths cannot differ.
    runs = None if slow_path() or _FOLDS_TO_ASCII.search(body) else \
        {r.lower() for r in re.findall(r"\w+", body)}

    def named_in_prose(name: str) -> bool:
        if runs is not None and name.isascii() and re.fullmatch(r"\w+", name):
            return name.lower() in runs
        return bool(re.search(rf"(?<!\w){re.escape(name)}\b", body, re.I))

    for name, container in sorted(ids.items()):
        if container in ORPHAN_EXEMPT:
            continue  # a decision is cited by consequence, not by key (report §3.5)
        if is_history(registry_entry(facts, container, name)):
            continue  # kept on purpose so it is not re-derived; nobody has to cite it
        if named_in_prose(name):
            continue
        # Cited by VALUE counts as cited. An orphan is an entry no doc mentions at
        # all — "measured, correct and dead". A `limits.cloudflare` whose 100 and 524
        # are quoted in prose is being read; nobody writes `limits.cloudflare` inline.
        # Case-insensitive: an entry whose text appears in prose with a different
        # capitalisation IS being read. Whether it was copied verbatim is check 1's
        # question and a human one; reporting it as an orphan says nobody reads it,
        # which is a different and wrong claim.
        low = body.lower()
        if any(v.lower() in low for v in entry_values(facts, container, name)):
            continue
        f.add(DRIFT, f"{container}.{name}",
              "never cited in any prose doc, by id or by value",
              "measured, correct and dead — cite it where it belongs, or drop it",
              "21 registry ids <-> prose")

    containers = "|".join(ID_CONTAINERS)
    for doc, text in prose.items():
        for lineno, line in enumerate(text.splitlines(), 1):
            # A qualified cross-set citation names the OWNING set on the same line,
            # either as a bare slug or — more often — as a path to its registry:
            #   Sale de `docs/features/chat-document-upload/_facts.yml defects.D6`
            # Those are legitimate (§2.2) and a mirror id is never the answer.
            quoted = re.findall(r"`([^`]+)`", line)
            if any(re.search(r"[a-z0-9]+-[a-z0-9-]{3,}", q)
                   and slug not in q for q in quoted):
                continue
            for container, name in re.findall(
                    rf"\b({containers})\.([A-Za-z0-9_]+)", line, re.I):
                container, name = norm(container), name
                owner = by_lower.get(name.lower())
                if owner == container:
                    continue
                if owner is not None:
                    f.add(CONTRADICTION, f"{doc}:{lineno}",
                          f"cites `{container}.{name}`, but `{name}` lives under "
                          f"`{owner}:` in the registry",
                          "an edit reparented it: the entry survived, its category "
                          "did not, and every check downstream reads it as the wrong "
                          "kind of thing",
                          "21 registry ids <-> prose")
                    continue
                if container not in facts:
                    f.add(CONTRADICTION, f"{doc}:{lineno}",
                          f"cites `{container}.{name}` but the registry has no "
                          f"`{container}:` key at all",
                          "the whole container is gone — an edit almost certainly "
                          "reparented its entries under a neighbouring key; compare "
                          "against the template before anything else",
                          "21 registry ids <-> prose")
                else:
                    f.add(DRIFT, f"{doc}:{lineno}",
                          f"cites `{container}.{name}`, which the registry does not "
                          "define",
                          "fix the id, or qualify it with the owning set's slug if it "
                          "belongs to a sibling set",
                          "21 registry ids <-> prose")


def check_phase_numbering(prose: dict[str, str], f: Findings) -> None:
    """§1.5. A "Fase 8" was inserted into a doc that already had a Fase 8 and a
    Fase 9. Caught by re-reading headings by hand, not by the audit."""
    for doc, text in prose.items():
        nums = [int(n) for n in re.findall(r"^#{2,4}\s+Fase\s+(\d+)", text, re.M)]
        if not nums:
            continue
        dupes = sorted({n for n in nums if nums.count(n) > 1})
        if dupes:
            f.add(CONTRADICTION, doc, f"duplicate phase numbers: {dupes}",
                  "renumber — a phase number is how doc 02 is navigated and cited",
                  "22 phase numbering")
        gaps = sorted(set(range(min(nums), max(nums) + 1)) - set(nums))
        if gaps:
            f.add(DRIFT, doc, f"missing phase numbers: {gaps}",
                  "a phase was removed without renumbering, or one is missing",
                  "22 phase numbering")


def pretty_path(facts: dict, path: str) -> str:
    """`defects[2]` -> `defects.D5`. A finding you cannot locate is half a finding,
    and a list index shifts the moment anyone inserts an entry above it."""
    def sub(m):
        container, idx = m.group(1), int(m.group(2))
        node = facts.get(container)
        if isinstance(node, list) and idx < len(node):
            entry = node[idx]
            if isinstance(entry, dict) and entry.get("id"):
                return f"{container}.{entry['id']}"
        return m.group(0)
    return re.sub(r"\b(\w+)\[(\d+)\]", sub, path)


def check_evidence_cmd_runnable(facts: dict, f: Findings) -> None:
    """§3.3. The protocol said "cmd not runnable here -> note it". Too soft. A defect
    carried `basis: measured` and was INVERTED — it claimed two names collide when they
    do not — and survived for months because its `cmd` was a placeholder that could
    never be re-run. A `measured` that cannot be re-executed verbatim is the only kind
    of lie that propagates to all three docs with perfect fidelity."""
    for path, node in walk(facts):
        if not (isinstance(node, dict) and norm(node.get("basis")) == "measured"):
            continue
        ev = node.get("evidence")
        ev = ev if isinstance(ev, dict) else {}  # a string here is drift, not a crash
        how = norm(ev.get("how"))
        cmd = str(ev.get("cmd", "") or "")
        if how not in EXECUTABLE_HOW or not cmd:
            continue  # `how: device|log|sentry` points at a UI or a procedure
        if PROSE_CMD_STARTERS.match(cmd) or "`" in cmd:
            f.add(CONTRADICTION, pretty_path(facts, path) or "_facts.yml",
                  f"`basis: measured` whose cmd is a prose reference, not a command: "
                  f"{cmd.strip()[:60]!r}",
                  "write the command that reproduces the value, or drop to "
                  "`basis: asserted` with a `falsified_by:`",
                  "24 cmd runnable verbatim")
            continue
        # `%{http_code}` / `%{time_total}` are curl --write-out directives, not
        # unfilled slots: a naive `{...}` sweep reports every measured curl probe.
        # Only _profile.yml's own substitution keys count as placeholders.
        holes = re.findall(
            r"<[a-z_][a-z_0-9]*>|(?<!%)\{(?:app_id|log_tag|path|slug)\}"
            r"|\bTBD\b|\bXXX\b", cmd)
        if holes:
            f.add(CONTRADICTION, pretty_path(facts, path) or "_facts.yml",
                  f"`basis: measured` whose cmd still has placeholders {holes}: "
                  f"{cmd.strip()[:60]!r}",
                  "substitute them from _profile.yml — a cmd nobody can paste is a "
                  "measurement nobody can repeat",
                  "24 cmd runnable verbatim")


def check_tracking(facts: dict, repo_root: Path, f: Findings) -> None:
    """§1.6. The skill's own rule is "cheap-to-verify state is never asserted", and
    `tracking.*` is the field that breaks it most often: `branch` said `main` while
    the real branch was the feature one, was corrected, and went wrong the other way
    after the merge. `issues: []` stayed empty in three sets after the issues existed.

    Only `branch` is settled here, and only when there IS a repo to settle it against:
    a set read out of a vault has no checkout, and reporting "not a branch" for
    "there is no repo here" is a different claim than the one the check makes.
    `issues`/`pr`/`milestone` live on GitHub, and an auditor that makes network calls
    is a different kind of tool — they are listed as a human pass instead."""
    tracking = facts.get("tracking")
    if not isinstance(tracking, dict):
        return
    branch = tracking.get("branch")
    in_repo = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=repo_root,
                             capture_output=True, text=True).returncode == 0
    if branch and in_repo:
        ok = subprocess.run(["git", "rev-parse", "--verify", "--quiet",
                             f"refs/heads/{branch}"],
                            cwd=repo_root, capture_output=True, text=True)
        if ok.returncode != 0:
            f.add(DRIFT, "tracking.branch",
                  f"`{branch}` is not a branch in this checkout",
                  "one command settles it (`git rev-parse --verify`), so asserting it "
                  "is the same defect as copying a test count",
                  "28 tracking vs reality")
    status = norm(facts.get("status"))
    if status == "shipped" and not tracking.get("shipped_in"):
        f.add(DRIFT, "tracking.shipped_in",
              "`status: shipped` with no `shipped_in:`",
              "the release tag is the one fact a shipped set is about; `shipped_on:` "
              "and `release_url:` beside it are where the date and the release page "
              "go, not a YAML comment. `scripts/ship.py <dir> --tag <tag>` writes "
              "the three",
              "28 tracking vs reality")
    if status in ("implementing", "shipped") and not (tracking.get("issues") or
                                                      tracking.get("pr")):
        f.add(DRIFT, "tracking",
              f"`status: {status}` with no `issues:` and no `pr:`",
              "the work exists somewhere trackable by now; an empty tracking block "
              "in a shipped set is a field nobody went back to fill",
              "28 tracking vs reality")
    rc_deltas = tracking.get("rc_deltas")
    if rc_deltas is not None:
        if not isinstance(rc_deltas, list):
            f.add(DRIFT, "tracking.rc_deltas",
                  "`rc_deltas:` must be a list of `{commit|pr, date, what, because}` dicts",
                  "record each post-RC adjustment as a mapping entry in `tracking.rc_deltas[]`",
                  "28 tracking vs reality")
        else:
            for idx, item in enumerate(rc_deltas):
                label = f"tracking.rc_deltas[{idx}]"
                if not isinstance(item, dict):
                    f.add(DRIFT, label, "must be a mapping `{commit|pr, date, what, because}`",
                          "replace with a dict carrying commit (or pr), date, what, because",
                          "28 tracking vs reality")
                    continue
                missing = []
                if not (item.get("commit") or item.get("pr")):
                    missing.append("commit|pr")
                for req in ("date", "what", "because"):
                    if not item.get(req):
                        missing.append(req)
                if missing:
                    f.add(DRIFT, label,
                          f"missing required field(s): {', '.join(missing)}",
                          "a post-RC delta needs commit/pr, ISO date, what changed, and because",
                          "28 tracking vs reality")
                elif to_date(item.get("date")) is None:
                    f.add(DRIFT, label,
                          f"date `{item.get('date')}` is not a valid ISO date",
                          "use YYYY-MM-DD",
                          "28 tracking vs reality")


def check_provider_behavior(facts: dict, f: Findings) -> None:
    """§3.4. `how: provider-behavior` claims what a third party ACTUALLY does, and
    the only acceptable value is an observed response — a status code and a body.
    A claim about a file-type filter was corrected twice in opposite directions
    because both times it reasoned about the provider's configuration instead of
    executing the flow."""
    for path, node in walk(facts):
        if not (isinstance(node, dict) and norm(node.get("basis")) == "measured"):
            continue
        ev = node.get("evidence")
        ev = ev if isinstance(ev, dict) else {}  # a string here is drift, not a crash
        if norm(ev.get("how")) != "provider-behavior":
            continue
        value = str(ev.get("value") or "")
        if not re.search(r"\b[1-5]\d{2}\b", value):
            f.add(CONTRADICTION, pretty_path(facts, path) or "_facts.yml",
                  "`how: provider-behavior` whose `value` records no observed HTTP "
                  f"status: {value[:60]!r}",
                  "run the flow and paste the response — status code and body. A "
                  "configuration is what you asked for; behavior is what you get, and "
                  "reasoning about the first is how this claim got corrected twice in "
                  "opposite directions",
                  "29 provider behavior is observed")


# --------------------------------------------------------------------------
# a measurement is a run, not a number (checks 30-33)
# --------------------------------------------------------------------------

# The three `how` values that denote a run A PERSON PERFORMED. `shell` and `git` are
# deliberately out: a command carries its own repeatability, and demanding a run count
# on every `git ls-files` would bury the cases where the count is the whole question.
VARIABLE_HOW = {"device", "log", "sentry"}
ABSENCE_HOW = VARIABLE_HOW | {"provider-behavior"}

# A value that reports nothing was found. The shapes seen in real registries, plus
# the two the Spanish-language sets produce. `{"monitors":[]}` is check 26's real
# case, read as data by a person and by nothing else.
ABSENCE_RE = re.compile(
    r"\b(?:0|no|zero|sin|ning[uú]n[ao]?)\s+"
    r"(?:events?|results?|rows?|hits?|matches|entries|eventos|resultados|filas|"
    r"coincidencias|registros)\b"
    r"|\bnot found\b|\bno matches\b|\bempty\b"
    r"|:\s*\[\s*\]\s*[}\]]|^\s*\[\s*\]\s*$", re.I)

CROSS_SET_RE = re.compile(
    r"([\w./-]*_facts\.yml)`?[\s`]*\b(%s)\.([A-Za-z0-9_]+)"
    % "|".join(ID_CONTAINERS), re.I)


def measured_runs(facts: dict):
    """Every `basis: measured` node whose `how:` is a run someone performed.

    An ABORTED run is not one of them. Its precondition could not be met, so it
    produced no datum — asking it for a sample size or a set of conditions is asking
    a run that did not happen how many times it happened. Check 32 is the one with
    something to say about those, and it says the whole of it."""
    for path, node in walk(facts):
        if not (isinstance(node, dict) and norm(node.get("basis")) == "measured"):
            continue
        ev = node.get("evidence")
        ev = ev if isinstance(ev, dict) else {}  # a string here is the basis gate's
        if norm(ev.get("outcome")).startswith("aborted"):
            continue
        if ev.get("derived_from"):
            continue        # not a run: its n/spread/conditions are its sources' (35)
        if norm(ev.get("how")) in VARIABLE_HOW:
            yield path, node, ev


def registry_entry(facts: dict, container: str, name: str):
    node = facts.get(container)
    if isinstance(node, dict):
        return node.get(name)
    if isinstance(node, list):
        return next((e for e in node
                     if isinstance(e, dict) and str(e.get("id")) == name), None)
    return None


def resolve_sibling_entry(rel: str, container: str, name: str,
                          spec_dir: Path, repo_root: Path,
                          cache: dict[Path, dict | None] | None = None
                          ) -> tuple[dict | None, Path | None]:
    """Resolve a qualified cross-set entry (`rel container.name`) against sibling facts.

    Paths resolve through (repo_root, spec_dir, spec_dir.parent); any path climbing
    out of the checkout or pointing back at the spec's own registry is skipped.
    Returns (entry, resolved_facts_path) or (None, None).
    """
    own = (spec_dir / "_facts.yml").resolve()
    repo_res = repo_root.resolve()
    path = None
    for base in (repo_root, spec_dir, spec_dir.parent):
        try:
            cand = (base / rel).resolve()
        except (OSError, ValueError):
            continue
        if repo_res not in cand.parents and cand != repo_res:
            continue
        if cand.is_file() and cand != own:
            path = cand
            break
    if path is None:
        return None, None
    sibling: dict | None = None
    if cache is not None and path in cache:
        sibling = cache[path]
    else:
        try:
            sibling = load_facts(path)
        except (yaml.YAMLError, OSError):
            sibling = None
        if cache is not None:
            cache[path] = sibling
    if not isinstance(sibling, dict):
        return None, path
    return registry_entry(sibling, norm(container), name), path


def load_profile(facts: dict, spec_dir: Path, repo_root: Path) -> dict:
    prof = facts.get("profile")
    if not prof:
        return {}
    path = next((b / str(prof) for b in (repo_root, spec_dir)
                 if (b / str(prof)).is_file()), None)
    if path is None:
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return {}       # the profile's shape is check 19's business, not this one
    return loaded if isinstance(loaded, dict) else {}


def check_sample_size(facts: dict, prose: dict[str, str], spec_dir: Path,
                      repo_root: Path, f: Findings) -> None:
    """Check 30. `value:` says what came back. Nothing in the four-field shape says
    how many times you looked, and three retractions came out of that one hole:
    `n=1` read as a constant. `limits.degradation_threshold_tiles` in a parent set
    was one run with no bar, cited by a second set, with half a spec hanging off it.
    """
    runs = list(measured_runs(facts))
    counted = [r for r in runs if r[2].get("n") is not None]

    if runs and not counted:
        # Same collapse as check 26: the field is newer than the set, and reporting
        # fifteen identical misses buries the contradictions beside them. A set where
        # SOME runs carry `n:` is the opposite case and is reported per entry.
        f.add(DRIFT, "_facts.yml",
              "no `evidence.n:` on " + (
                  "the only measurement" if len(runs) == 1
                  else f"any of the {len(runs)} measurements") +
              " taken from a run (`how: device|log|sentry`)",
              "how many times a person repeated a procedure is not recoverable from "
              "its output — record it once per entry, `n: 1` included",
              "30 sample size and spread")
    else:
        for path, node, ev in runs:
            where = pretty_path(facts, path) or "_facts.yml"
            if ev.get("n") is None:
                f.add(DRIFT, where,
                      "`basis: measured` from a run with no `evidence.n:`, in a set "
                      "that records it elsewhere",
                      "somebody adopted the field and skipped this run; write the "
                      "count, `n: 1` included",
                      "30 sample size and spread")
                continue
            try:
                n = int(str(ev["n"]).strip())
            except ValueError:
                f.add(DRIFT, where,
                      f"`evidence.n: {ev['n']!r}` is not a run count",
                      "an integer — the number of times the procedure was performed",
                      "30 sample size and spread")
                continue
            if ev.get("spread"):
                continue
            if n <= 1:
                f.add(POLISH, where,
                      "`n: 1` with no `spread:` — one run reported as a bare value",
                      "legitimate as a measurement, unreadable as one: add `spread:` "
                      "(even `'single run, range unknown'`) so the next set does not "
                      "read it as a constant",
                      "30 sample size and spread")
            else:
                f.add(DRIFT, where,
                      f"`n: {n}` with no `spread:` — {n} runs reported as one number",
                      "you observed a range and reported its midpoint; write the "
                      "observed extremes, verbatim (`'0..308 fallas'`)",
                      "30 sample size and spread")

    siblings_cache: dict[Path, dict | None] = {}
    for doc, text in prose.items():
        for lineno, line in enumerate(text.splitlines(), 1):
            for rel, container, name in CROSS_SET_RE.findall(line):
                entry, path = resolve_sibling_entry(rel, container, name, spec_dir,
                                                    repo_root, siblings_cache)
                if not isinstance(entry, dict) or path is None:
                    continue
                sibling = siblings_cache.get(path) or {}
                single = single_runs_behind(sibling, entry, spec_dir=path.parent,
                                            repo_root=repo_root, cache=siblings_cache)
                if not single:
                    continue
                via = ("" if single == [f"{norm(container)}.{name}"]
                       else f" (derived from {', '.join(f'`{r}`' for r in single)})")
                f.add(DRIFT, f"{doc}:{lineno}",
                      f"cites `{container}.{name}` from `{rel}`, which was measured "
                      f"once (`n: 1`) with no `spread:`{via}",
                      "this is where one run becomes a constant: the citing set sees "
                      "a number, a path and an id, and not that the owner looked once "
                      "— re-measure in the owning set, or carry the caveat here",
                      "30 sample size and spread")

    # In addition to prose citations, a qualified derived_from reference to an n: 1
    # source with no spread is reported by check 30 as well.
    for path, node in walk(facts):
        if not isinstance(node, dict):
            continue
        ev = node.get("evidence")
        if not isinstance(ev, dict) or not ev.get("derived_from"):
            continue
        where = pretty_path(facts, path) or "_facts.yml"
        for ref in as_list(ev.get("derived_from")):
            q_parsed = parse_qualified_ref(ref)
            if not q_parsed:
                continue
            rel, container, name = q_parsed
            entry, sib_path = resolve_sibling_entry(rel, container, name, spec_dir,
                                                    repo_root, siblings_cache)
            if not isinstance(entry, dict) or sib_path is None:
                continue
            sibling = siblings_cache.get(sib_path) or {}
            single = single_runs_behind(sibling, entry, spec_dir=sib_path.parent,
                                        repo_root=repo_root, cache=siblings_cache)
            if not single:
                continue
            via = ("" if single == [f"{norm(container)}.{name}"]
                   else f" (derived from {', '.join(f'`{r}`' for r in single)})")
            f.add(DRIFT, where,
                  f"cites `{container}.{name}` from `{rel}`, which was measured "
                  f"once (`n: 1`) with no `spread:`{via}",
                  "this is where one run becomes a constant: the citing set sees "
                  "a number, a path and an id, and not that the owner looked once "
                  "— re-measure in the owning set, or carry the caveat here",
                  "30 sample size and spread")


def check_run_conditions(facts: dict, spec_dir: Path, repo_root: Path,
                         f: Findings) -> None:
    """Check 31. Four events varied 2.3x in bitrate (3.47 / 6.76 / 8.01 / 8.20 Mbps)
    and no number in either of two related sets recorded which event produced it.
    They were compared anyway, and the comparison decided the scope.

    Which axes vary is a property of the repo, so the required keys come from
    `_profile.yml conditions_required:` — the same split as the commands. The
    depends_on half needs no profile and is never switchable off."""
    required = load_profile(facts, spec_dir, repo_root).get("conditions_required")
    required = [str(k) for k in required] if isinstance(required, list) else []

    for path, node, ev in measured_runs(facts):
        cond = ev.get("conditions")
        cond = cond if isinstance(cond, dict) else {}
        missing = [k for k in required
                   if cond.get(k) is None or str(cond.get(k)).strip() == ""]
        if missing:
            f.add(DRIFT, pretty_path(facts, path) or "_facts.yml",
                  "`evidence.conditions:` does not record "
                  f"{', '.join(f'`{k}`' for k in missing)}",
                  "the profile names these as varying in this repo, so the run did "
                  "not control them and the value cannot be compared against another "
                  "run without them",
                  "31 conditions of the run")

    by_id: dict[str, tuple[str, dict]] = {}
    for path, node in walk(facts):
        if isinstance(node, dict) and node.get("id"):
            by_id.setdefault(str(node["id"]), (path, node))

    for path, node in walk(facts):
        if not (isinstance(node, dict) and node.get("depends_on")):
            continue
        ev = node.get("evidence")
        mine = ev.get("conditions") if isinstance(ev, dict) else None
        if not isinstance(mine, dict):
            continue
        for dep in node.get("depends_on") or []:
            target = by_id.get(str(dep), (None, {}))[1]
            tev = target.get("evidence") if isinstance(target, dict) else None
            theirs = tev.get("conditions") if isinstance(tev, dict) else None
            if not isinstance(theirs, dict):
                continue
            clash = [k for k in mine
                     if k in theirs
                     and str(mine[k]).strip() != str(theirs[k]).strip()]
            if clash:
                f.add(CONTRADICTION, pretty_path(facts, path) or "_facts.yml",
                      f"rests on `{dep}`, measured under different "
                      f"{', '.join(f'`{k}`' for k in clash)} "
                      f"({', '.join(f'{k}: {mine[k]} vs {theirs[k]}' for k in clash)})",
                      "the derived claim compares two runs across a variable nobody "
                      "held fixed — re-measure both under one set of conditions, or "
                      "state which one the conclusion is scoped to",
                      "31 conditions of the run")


def check_aborted_runs(facts: dict, f: Findings) -> None:
    """Check 32. A confound was marked BEFORE a device run and the run happened
    anyway; it cost a retraction and a full build/install/navigate cycle. The number
    that came back was not a weak measurement — it was not a measurement, and the
    damage was done when it got reinterpreted instead of discarded."""
    for path, node in walk(facts):
        if not isinstance(node, dict):
            continue
        ev = node.get("evidence")
        ev = ev if isinstance(ev, dict) else {}
        if not norm(ev.get("outcome")).startswith("aborted"):
            continue
        where = pretty_path(facts, path) or "_facts.yml"
        if norm(node.get("basis")) == "measured":
            f.add(CONTRADICTION, where,
                  f"`basis: measured` on a run recorded as `{ev['outcome']}`",
                  "an aborted run is not a measurement — `basis:` stays `asserted` "
                  "and `falsified_by:` stays where it was",
                  "32 aborted run produced no datum")
        if ev.get("value") is not None and str(ev.get("value")).strip():
            f.add(CONTRADICTION, where,
                  f"a run recorded as `{ev['outcome']}` still carries a `value:`: "
                  f"{str(ev['value']).strip()[:60]!r}",
                  "the precondition was missing, so that number answers a different "
                  "question — delete it. Qualifying it in prose puts the caveat in "
                  "one document and the number in three",
                  "32 aborted run produced no datum")
        if not ev.get("aborted_because"):
            f.add(DRIFT, where,
                  f"`{ev['outcome']}` with no `aborted_because:`",
                  "name the precondition that could not be met, in the terms of the "
                  "claim — otherwise the next session re-runs it the same way",
                  "32 aborted run produced no datum")


def check_absence_of_signal(facts: dict, f: Findings) -> None:
    """Check 33. Four player buckets reach Sentry through
    `usePlayerActions.js:399 onError`. The failure under investigation raises no
    error: it is invisible by construction, and an empty query over it says nothing.
    The check before "this does not happen in production" is "does the path emit?",
    never "is there a signature?"."""
    for path, node in walk(facts):
        if not (isinstance(node, dict) and norm(node.get("basis")) == "measured"):
            continue
        ev = node.get("evidence")
        ev = ev if isinstance(ev, dict) else {}
        if norm(ev.get("how")) not in ABSENCE_HOW:
            continue        # a git/shell absence is deterministic — check 1b's
        where = pretty_path(facts, path) or "_facts.yml"
        declared = str(ev.get("absence") or "").strip().lower() in ("true", "yes", "1")
        if "absence" in ev and not declared:
            # `absence: false` is the author saying the value is an observation
            # that happens to read like an empty result — a note on where the
            # focus ended up, a count that is legitimately zero. The regex is a
            # heuristic over prose; an explicit declaration outranks it.
            continue

        if not declared:
            value = str(ev.get("value") or "")
            if value and ABSENCE_RE.search(value):
                f.add(DRIFT, where,
                      f"`value` records an absence of signal — {value.strip()[:60]!r} "
                      "— with no `absence:` declared",
                      "an empty result is not evidence of non-occurrence until the "
                      "path is known to emit: `absence: true`, `emits:` (the "
                      "`file:line` that would have produced it) and `sample_rate:` — "
                      "or `absence: false` if the value is an observation that only "
                      "reads like an empty result",
                      "33 absence of signal")
            continue

        if "emits" not in ev:
            f.add(DRIFT, where,
                  "`absence: true` with no `emits:`",
                  "name the `file:line` that would have produced the signal — the "
                  "question is \"does the path emit?\", and this entry never asked it",
                  "33 absence of signal")
        elif ev.get("emits") is None:
            # An explicit null is a declaration, same as check 14's `log_line: null`
            # — and here the declaration is the decisive finding, not the out.
            f.add(DRIFT, where,
                  "`absence: true` with `emits: null` — nothing emits this signal",
                  "its absence is therefore not evidence of non-occurrence: drop to "
                  "`basis: asserted`, or make the emitter a `changes[]` entry and "
                  "measure after it ships",
                  "33 absence of signal")
        if "sample_rate" not in ev:
            f.add(DRIFT, where,
                  "`absence: true` with no `sample_rate:`",
                  "at `0.2`, four of five occurrences never appear and an empty "
                  "result is the expected output of a system that IS failing; "
                  "`null` means unsampled and settles it",
                  "33 absence of signal")

# --------------------------------------------------------------------------
# derived evidence, retractions and corrections (checks 35, 36)
# --------------------------------------------------------------------------

def parse_ref(ref) -> tuple[str, str] | None:
    """`limits.x` -> ("limits", "x"). Only the registry's own containers qualify: a
    bare `x` could be anything, and guessing its container is how a citation ends
    up resolving to the wrong entry."""
    m = re.fullmatch(r"\s*(%s)\.([A-Za-z0-9_]+)\s*" % "|".join(ID_CONTAINERS),
                     str(ref), re.I)
    return (norm(m.group(1)), m.group(2)) if m else None


def parse_qualified_ref(ref) -> tuple[str, str, str] | None:
    """Parse a cross-set qualified ref: `path/_facts.yml limits.key`.

    Accepts optional backticks or quotes around the path or entire ref.
    Returns (rel, container, name) or None.
    """
    m = re.fullmatch(
        r"\s*`?([\w./-]*_facts\.yml)`?[\s`]+\b(%s)\.([A-Za-z0-9_]+)`?\s*"
        % "|".join(ID_CONTAINERS), str(ref), re.I)
    return (m.group(1), norm(m.group(2)), m.group(3)) if m else None


def as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def single_runs_behind(facts: dict, entry: dict, seen: set | None = None,
                       label: str = "",
                       spec_dir: Path | None = None,
                       repo_root: Path | None = None,
                       cache: dict[Path, dict | None] | None = None) -> list[str]:
    """The `n: 1`, spread-less runs a value ultimately rests on.

    A measured entry answers for itself. A derived one inherits its sources' bar —
    that is the whole point of deriving instead of re-typing `n` and `spread` — so
    it is exactly as single-run as the weakest thing it names.
    Cross-set `derived_from` references are resolved against sibling facts when
    spec_dir and repo_root are provided.
    """
    ev = entry.get("evidence")
    ev = ev if isinstance(ev, dict) else {}
    refs = as_list(ev.get("derived_from"))
    if not refs:
        return ([label or "?"] if str(ev.get("n") or "").strip() == "1"
                and not ev.get("spread") else [])
    seen = seen if seen is not None else set()
    out: list[str] = []
    for ref in refs:
        q_parsed = parse_qualified_ref(ref)
        if q_parsed:
            rel, c, k = q_parsed
            token = f"{rel} {c}.{k}"
            if token in seen:
                continue
            seen.add(token)
            if spec_dir and repo_root:
                parent, _ = resolve_sibling_entry(rel, c, k, spec_dir, repo_root, cache)
                if isinstance(parent, dict):
                    # For sibling entries, resolve their sources within the sibling facts
                    path_key = next((b / rel for b in (repo_root, spec_dir, spec_dir.parent)
                                     if (b / rel).is_file()), None)
                    parent_spec_dir = path_key.parent if path_key else spec_dir
                    out += single_runs_behind(facts, parent, seen, f"{c}.{k}",
                                              spec_dir=parent_spec_dir,
                                              repo_root=repo_root,
                                              cache=cache)
            continue

        parsed = parse_ref(ref)
        if not parsed or parsed in seen:
            continue
        seen.add(parsed)
        parent = registry_entry(facts, *parsed)
        if isinstance(parent, dict):
            out += single_runs_behind(facts, parent, seen, ".".join(parsed),
                                      spec_dir=spec_dir, repo_root=repo_root,
                                      cache=cache)
    return out


def is_retracted(entry) -> bool:
    return isinstance(entry, dict) and bool(entry.get("retracted_on"))


def is_corrected(entry) -> bool:
    return isinstance(entry, dict) and bool(entry.get("corrected_on"))


def is_history(entry) -> bool:
    """Kept on purpose and allowed to go uncited: a retracted entry stays so it is
    not re-derived, a retired criterion stays so its citations keep resolving."""
    return is_retracted(entry) or (isinstance(entry, dict)
                                   and norm(entry.get("status")) == "retired")


# What "mentions the correction" means mechanically: the citing paragraph or entry
# says so in words, or names the entry that superseded the one it cites. Both
# languages the real sets are written in.
CORRECTION_WORD_RE = re.compile(
    r"\bretract\w*|\bretract[oó]\w*|\bcorreg\w*|\bcorrecci[oó]n\w*|\bcorrected\b|"
    r"\bcorrection\w*|\bsupersed\w*|\breemplaz\w*|\bno longer holds\b|"
    r"\bya no (?:vale|rige|es cierto)\b", re.I)


def superseding_refs(entry: dict) -> list[str]:
    return [str(r) for key in ("retracted_by", "corrected_by")
            for r in as_list(entry.get(key)) if r]


def mentions_correction(text: str, entry: dict) -> bool:
    if CORRECTION_WORD_RE.search(text):
        return True
    for ref in superseding_refs(entry):
        name = ref.rsplit(".", 1)[-1]
        if ref in text or re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", text):
            return True
    return False


def correction_state(entry: dict) -> str:
    if is_retracted(entry):
        by = ", ".join(superseding_refs(entry)) or "no replacement"
        return f"retracted on {entry['retracted_on']} ({by})"
    return f"corrected on {entry['corrected_on']}" + (
        f" ({', '.join(superseding_refs(entry))})" if superseding_refs(entry) else "")


def check_derived_evidence(facts: dict, spec_dir: Path, repo_root: Path,
                           f: Findings) -> None:
    """Check 35. `evidence: { derived_from: [limits.x, limits.y], date, value }`.

    A conclusion read off measurements that already live in the registry is not a
    new run, and forcing it into the run shape made authors copy `n:` and `spread:`
    from the entries it rested on — two copies of one bar, the drift this skill
    exists to stop. Real case: six defects of one research set went `measured` by
    naming limits inside `cmd:` as prose, and the audit then demanded `n`/`spread`
    that already lived in those limits.

    It counts as `measured` only while everything it names does. A source that is
    `asserted`, `decided`, retracted or missing makes the derived value a claim the
    registry cannot back — CONTRADICTION, the same severity as a `measured` whose
    `cmd` cannot be re-run (check 24). A corrected source is DRIFT unless the entry
    says it took the correction into account. Sibling sets may be named via qualified
    references `path/_facts.yml container.key`."""
    graph: dict[str, list[tuple[str, str]]] = {}
    sibling_cache: dict[Path, dict | None] = {}
    for path, node in walk(facts):
        if not isinstance(node, dict):
            continue
        ev = node.get("evidence")
        if not isinstance(ev, dict) or not ev.get("derived_from"):
            continue
        where = pretty_path(facts, path) or "_facts.yml"
        text = yaml.safe_dump(node, allow_unicode=True)
        edges = []
        for ref in as_list(ev.get("derived_from")):
            q_parsed = parse_qualified_ref(ref)
            if q_parsed:
                rel, container, name = q_parsed
                target, sib_path = resolve_sibling_entry(rel, container, name,
                                                         spec_dir, repo_root,
                                                         sibling_cache)
                label = f"{container}.{name}"
                if sib_path is None or not isinstance(target, dict):
                    f.add(CONTRADICTION, where,
                          f"`derived_from` names `{ref}`, which this registry does not "
                          "define",
                          "a derived value is only as real as its sources — fix the "
                          "reference, or drop to `basis: asserted`",
                          "35 derived evidence")
                    continue
                if is_retracted(target):
                    f.add(CONTRADICTION, where,
                          f"derived from `{label}`, {correction_state(target)}",
                          "a retracted measurement backs nothing: re-derive from what "
                          "replaced it, or drop to `basis: asserted`",
                          "35 derived evidence")
                elif norm(target.get("basis")) != "measured":
                    f.add(CONTRADICTION, where,
                          f"derived from `{label}`, which is `basis: "
                          f"{norm(target.get('basis')) or 'absent'}`",
                          "derived evidence counts as `measured` only while every source "
                          "is — measure the source, or drop this to `basis: asserted`",
                          "35 derived evidence")
                elif is_corrected(target) and not mentions_correction(text, target):
                    f.add(DRIFT, where,
                          f"derived from `{label}`, {correction_state(target)}, and "
                          "the entry does not mention the correction",
                          "re-read the source against its `correction:` and say in this "
                          "entry that the derivation still holds",
                          "35 derived evidence")
                continue

            parsed = parse_ref(ref)
            target = registry_entry(facts, *parsed) if parsed else None
            if not isinstance(target, dict):
                f.add(CONTRADICTION, where,
                      f"`derived_from` names `{ref}`, which this registry does not "
                      "define" + ("" if parsed else " (write it `<container>.<id>`)"),
                      "a derived value is only as real as its sources — fix the "
                      "reference, or drop to `basis: asserted`",
                      "35 derived evidence")
                continue
            edges.append(parsed)
            label = ".".join(parsed)
            if is_retracted(target):
                f.add(CONTRADICTION, where,
                      f"derived from `{label}`, {correction_state(target)}",
                      "a retracted measurement backs nothing: re-derive from what "
                      "replaced it, or drop to `basis: asserted`",
                      "35 derived evidence")
            elif norm(target.get("basis")) != "measured":
                f.add(CONTRADICTION, where,
                      f"derived from `{label}`, which is `basis: "
                      f"{norm(target.get('basis')) or 'absent'}`",
                      "derived evidence counts as `measured` only while every source "
                      "is — measure the source, or drop this to `basis: asserted`",
                      "35 derived evidence")
            elif is_corrected(target) and not mentions_correction(text, target):
                f.add(DRIFT, where,
                      f"derived from `{label}`, {correction_state(target)}, and "
                      "the entry does not mention the correction",
                      "re-read the source against its `correction:` and say in this "
                      "entry that the derivation still holds",
                      "35 derived evidence")
        graph[path] = edges

    # A derivation that reaches itself rests on nothing measured at all.
    def reaches(start: tuple[str, str], goal: tuple[str, str], seen: set) -> bool:
        if start == goal:
            return True
        if start in seen:
            return False
        seen.add(start)
        entry = registry_entry(facts, *start)
        ev = entry.get("evidence") if isinstance(entry, dict) else None
        refs = as_list(ev.get("derived_from")) if isinstance(ev, dict) else []
        return any(reaches(p, goal, seen) for p in map(parse_ref, refs) if p)

    for container in ID_CONTAINERS:
        for name, entry in registry_container_entries(facts, container).items():
            ev = entry.get("evidence") if isinstance(entry, dict) else None
            if not (isinstance(ev, dict) and ev.get("derived_from")):
                continue
            me = (container, name)
            if any(reaches(p, me, set())
                   for p in map(parse_ref, as_list(ev["derived_from"])) if p):
                f.add(CONTRADICTION, f"{container}.{name}",
                       "`derived_from` is circular — following it leads back here",
                       "at least one link in the chain has to be a run somebody "
                       "performed",
                       "35 derived evidence")


def registry_scopes(facts: dict):
    """-> (label, entry, text without derived_from). One scope per registry entry:
    a correction mentioned anywhere in the citing entry counts, the same way a
    paragraph is the unit in prose."""
    for key, node in facts.items():
        if key in ID_CONTAINERS:
            for name, entry in registry_container_entries(facts, key).items():
                yield f"{key}.{name}", entry, scope_text(entry)
        elif isinstance(node, (dict, list)):
            yield str(key), node, scope_text(node)


def scope_text(node) -> str:
    parts = []
    for path, sub in walk(node):
        if ".derived_from" in f".{path}" or isinstance(sub, (dict, list)) or sub is None:
            continue
        parts.append(str(sub))
    return "\n".join(parts)


def prose_paragraphs(text: str):
    """-> (first line number, [(line number, line)]). A paragraph is a run of
    non-blank lines; a table row is its own paragraph, because one row mentioning a
    retraction says nothing about the row below it."""
    block: list[tuple[int, str]] = []
    for lineno, line in enumerate(blank_fences(text).splitlines(), 1):
        if not line.strip():
            if block:
                yield block
            block = []
        elif line.lstrip().startswith("|"):
            if block:
                yield block
            yield [(lineno, line)]
            block = []
        else:
            block.append((lineno, line))
    if block:
        yield block


def check_corrections(facts: dict, prose: dict[str, str], spec_dir: Path,
                      repo_root: Path, f: Findings, c: Candidates) -> None:
    """Check 36. `retracted_on` / `retracted_by` and `corrected_on` / `corrected_by` /
    `correction` were already in use, by hand, and nothing read them. So an entry
    could be retracted in its own registry while every sentence resting on it — in
    this set or in another one — went on quoting it as if it held.

    Real case: `sports-multiview-grid` cites limits of the research set that owns
    them. When the research corrected one, nothing told the grid.

    Citations are read where a program can see them: `container.id` in this set's
    docs and registry, and `` `docs/features/<slug>/_facts.yml` container.id `` for
    another set's entries — resolved by loading that registry, exactly as check 30
    does. A citation is fine when its paragraph (prose) or entry (registry) names
    the replacement or says the word; `_log.md` is history and is never read.

    The two states do not get the same verdict, and running it on the real sets is
    what decided that. A RETRACTED entry no longer holds, so a sentence resting on
    it without saying so is wrong whenever it was written — DRIFT. A CORRECTED entry
    is usually corrected in place: its value is fixed, and a sentence written after
    the fix cites the right thing without any reason to mention the history. Nothing
    in a markdown line says when it was written. Measured on two real sets: of nine
    such citations, the two in the research set were notes written before the
    correction and framed exactly the way it inverted; the seven in the other set
    cited an entry rewritten and renamed in place, one of them in a paragraph that
    says outright "the first reading was wrong". So a corrected citation is a
    candidate, and a person decides which side of the correction it was written on."""
    own_ids = registry_ids(facts)

    # Format: the fields that make a retraction or correction legible later.
    for label, entry, _ in registry_scopes(facts):
        if not isinstance(entry, dict):
            continue
        if is_retracted(entry) and not (entry.get("retracted_by")
                                        or entry.get("retracted_because")):
            f.add(DRIFT, label, "`retracted_on:` with no `retracted_by:` and no "
                  "`retracted_because:`",
                  "name the entry that replaced it, or say why it was wrong — a bare "
                  "date tells the next reader that something happened, not what",
                  "36 retractions and corrections")
        if is_corrected(entry) and not entry.get("correction"):
            f.add(DRIFT, label, "`corrected_on:` with no `correction:`",
                  "state what changed, in one sentence a citing set can quote",
                  "36 retractions and corrections")
        for ref in superseding_refs(entry):
            parsed = parse_ref(ref)
            if parsed and registry_entry(facts, *parsed) is None:
                f.add(DRIFT, label, f"superseded by `{ref}`, which this registry "
                      "does not define",
                      "fix the reference — a reader following it lands nowhere",
                      "36 retractions and corrections")

    siblings: dict[Path, dict | None] = {}

    def sibling_entry(rel: str, container: str, name: str):
        entry, _ = resolve_sibling_entry(rel, container, name, spec_dir, repo_root,
                                         cache=siblings)
        return entry

    containers = "|".join(ID_CONTAINERS)
    local_re = re.compile(rf"\b({containers})\.([A-Za-z0-9_]+)", re.I)

    def citations(text: str):
        """-> [(label, target entry, origin)] for every retracted/corrected cite."""
        out, spans = [], []
        for m in CROSS_SET_RE.finditer(text):
            spans.append((m.start(), m.end()))
            rel, container, name = m.groups()
            target = sibling_entry(rel, container, name)
            if is_retracted(target) or is_corrected(target):
                out.append((f"{norm(container)}.{name}", target, rel))
        for m in local_re.finditer(text):
            if any(a <= m.start() < b for a, b in spans):
                continue
            container, name = norm(m.group(1)), m.group(2)
            if own_ids.get(name) != container:
                continue
            target = registry_entry(facts, container, name)
            if is_retracted(target) or is_corrected(target):
                out.append((f"{container}.{name}", target, None))
        return out

    def report_one(where: str, label: str, target: dict, origin: str | None) -> None:
        src = f" in `{origin}`" if origin else ""
        if not is_retracted(target):
            c.add("36", where,
                  f"cites `{label}`{src}, {correction_state(target)}, and does not "
                  "mention it — written before the correction, or against the "
                  "corrected version?")
            return
        f.add(DRIFT, where,
              f"cites `{label}`{src}, {correction_state(target)}, without mentioning "
              "it",
              "say it in the same paragraph — the replacement's id or the word — "
              "or stop resting on it; a citation that reads as if the entry still "
              "held is how a correction fails to reach the sets built on it",
              "36 retractions and corrections")

    for label, entry, text in registry_scopes(facts):
        seen = set()
        for cited, target, origin in citations(text):
            if origin is None and (cited == label
                                   or label in superseding_refs(target)):
                continue    # the entry itself, or the one that replaced it
            if cited in seen or mentions_correction(text, target):
                continue
            seen.add(cited)
            report_one(label, cited, target, origin)

    for doc, body in prose.items():
        if doc == "_log.md":
            continue
        for block in prose_paragraphs(body):
            text = "\n".join(line for _, line in block)
            seen = set()
            for cited, target, origin in citations(text):
                if cited in seen or mentions_correction(text, target):
                    continue
                seen.add(cited)
                lineno = next((n for n, line in block if cited in line
                               or cited.split(".", 1)[1] in line), block[0][0])
                report_one(f"{doc}:{lineno}", cited, target, origin)


def check_cross_set_value_parity(facts: dict, prose: dict[str, str],
                                 spec_dir: Path, repo_root: Path,
                                 f: Findings) -> None:
    """Check 44. A qualified citation carries the owner's current value.

    Real case: two sibling sets (a parent "tiles" research set and a child "multiview
    grid" set) cite the same measurements — fps per tile, CPU per tile. Inside one
    set the registry stops copies drifting; across sets the same copying happens
    again and nothing checks it: when the parent re-measured and changed the value,
    the child's prose kept the old number and audited clean.

    Every qualified citation in a registered doc's prose (not `_log.md`, not inside
    code fences) and in the registry's own prose fields (`note:`, `because:`, … via
    `registry_scopes`) is checked:
      - resolve the sibling entry; if the file resolves but the entry does not
        exist -> DRIFT "cites `<container>.<id>` from `<rel>`, which that registry does not define".
      - take the entry's citable value: `value:` if present, else the entry's scalar
        when the entry itself is a scalar under `limits`/`constants`, else skip
        (an entry with no single value has nothing to compare; say so in a comment).
      - the value, as a string, must appear verbatim in the same paragraph as the
        citation; otherwise DRIFT "cites `<container>.<id>` from `<rel>` (now `<value>`)
        and this paragraph does not carry that value — the owner changed it, or it was copied by hand".
    """
    cache: dict[Path, dict | None] = {}

    def citable_value(container: str, entry: dict | str | int | float | bool | None):
        if isinstance(entry, dict):
            val = entry.get("value")
            if val is not None:
                return val
            ev = entry.get("evidence")
            if isinstance(ev, dict) and ev.get("value") is not None:
                return ev["value"]
            return None
        if container in ("limits", "constants") and isinstance(entry, (str, int, float, bool)):
            return entry
        # An entry with no single value has nothing to compare; say so in a comment.
        return None

    # Check registry scopes (registry's own prose fields)
    for label, _, text in registry_scopes(facts):
        for rel, container, name in CROSS_SET_RE.findall(text):
            entry, path = resolve_sibling_entry(rel, container, name, spec_dir,
                                                repo_root, cache)
            if path is None:
                continue
            if entry is None:
                f.add(DRIFT, label,
                      f"cites `{container}.{name}` from `{rel}`, which that "
                      "registry does not define",
                      "fix the id or the path — the citing entry points at a datum "
                      "that does not exist in the owning set",
                      "44 cross-set value parity")
                continue
            val = citable_value(container, entry)
            if val is None:
                # An entry with no single value has nothing to compare: skip
                continue
            if str(val) not in text:
                f.add(DRIFT, label,
                      f"cites `{container}.{name}` from `{rel}` (now `{val}`) and "
                      "this paragraph does not carry that value — the owner changed "
                      "it, or it was copied by hand",
                      "update the cited number to match the owner, or explain the "
                      "divergence",
                      "44 cross-set value parity")

    # Check prose documents
    for doc, body in prose.items():
        if doc == "_log.md":
            continue
        for block in prose_paragraphs(body):
            text = "\n".join(line for _, line in block)
            for rel, container, name in CROSS_SET_RE.findall(text):
                entry, path = resolve_sibling_entry(rel, container, name, spec_dir,
                                                    repo_root, cache)
                if path is None:
                    continue
                lineno = next((n for n, line in block if rel in line and name in line),
                              next((n for n, line in block if name in line), block[0][0]))
                where = f"{doc}:{lineno}"
                if entry is None:
                    f.add(DRIFT, where,
                          f"cites `{container}.{name}` from `{rel}`, which that "
                          "registry does not define",
                          "fix the id or the path — the citing paragraph points at a "
                          "datum that does not exist in the owning set",
                          "44 cross-set value parity")
                    continue
                val = citable_value(container, entry)
                if val is None:
                    # An entry with no single value has nothing to compare: skip
                    continue
                if str(val) not in text:
                    f.add(DRIFT, where,
                          f"cites `{container}.{name}` from `{rel}` (now `{val}`) and "
                          "this paragraph does not carry that value — the owner changed "
                          "it, or it was copied by hand",
                          "update the cited number to match the owner, or explain the "
                          "divergence",
                          "44 cross-set value parity")


# How far ahead an `accepted.until:` is announced as coming due. Two weeks is the
# lead a measurement needs to be scheduled rather than improvised the day G1 bites.
EXPIRY_WARNING_DAYS = 14


def expired_accepted_risks(facts: dict, today: datetime.date | None = None
                           ) -> list[dict]:
    """Active asserted defects whose `accepted.until:` has already passed.
    Unlike G1 in status_gate() — which only fires once `status: shipped` —
    preflight surfaces expired deferrals on any stage so they cannot sit
    silently past their deadline."""
    today = today or datetime.date.today()
    out = []
    for d in facts.get("defects") or []:
        if not isinstance(d, dict):
            continue
        if norm(d.get("status")) in ("dead", "fixed"):
            continue
        if norm(d.get("basis")) != "asserted":
            continue
        state, detail = accepted_state(d, today)
        if state == "expired":
            acc = d.get("accepted") or {}
            until = acc.get("until")
            if isinstance(until, datetime.datetime):
                until = until.date()
            elif not isinstance(until, datetime.date):
                try:
                    until = datetime.date.fromisoformat(str(until).strip())
                except ValueError:
                    until = None
            days_overdue = (today - until).days if until else None
            out.append({
                "id": str(d.get("id", "?")),
                "detail": detail,
                "until": until.isoformat() if until else str(acc.get("until", "")),
                "days_overdue": days_overdue,
            })
    return out


def due_accepted_risks(facts: dict, today: datetime.date | None = None
                       ) -> list[tuple[str, str, str, int | None]]:
    """Accepted risks due within EXPIRY_WARNING_DAYS. Factored so report() and
    open_items() cannot drift on which risks demand action."""
    risks = live_accepted_risks(facts, today)
    return [r for r in risks if r[3] is not None and r[3] <= EXPIRY_WARNING_DAYS]


def live_accepted_risks(facts: dict, today: datetime.date | None = None
                        ) -> list[tuple[str, str, str, int | None, list[dict]]]:
    """Deferrals with a deadline that has not arrived. Not findings — but not
    silence either: the audit names them and their expiry, which is the whole
    reason the field exists rather than a note in a log entry.

    -> (id, detail, because, days left, closing_criteria).
    Days left is what lets the report separate the ones coming due: a list of four
    risks all printed the same way reads as "handled" until the morning G1 refuses
    all four at once. Real case: four risks of one research set, accepted together,
    all expire on 2026-10-23.

    `closing_criteria` lists the criteria that declare `closes: <defect_id>`, with
    their attempt count and last attempt, so an audit can say e.g. "and AC23 has one
    blocked attempt behind it"."""
    today = today or datetime.date.today()
    closing_by_defect: dict[str, list[dict]] = {}
    for crit in normalize_acceptance(facts):
        closes = crit.get("closes")
        if closes:
            did = str(closes).strip()
            attempts = crit.get("attempts") or []
            last = None
            if attempts and isinstance(attempts[-1], dict):
                last = dict(attempts[-1])
                if isinstance(last.get("date"), (datetime.date, datetime.datetime)):
                    last["date"] = last["date"].isoformat()
            closing_by_defect.setdefault(did, []).append({
                "id": crit["id"],
                "attempts_count": len(attempts),
                "last_attempt": last
            })


    out = []
    for d in facts.get("defects") or []:
        if not isinstance(d, dict):
            continue
        state, detail = accepted_state(d, today)
        if state == "live":
            acc = d.get("accepted") or {}
            because = str(acc.get("because", "")).strip()
            until = acc.get("until")
            if not isinstance(until, datetime.date):
                try:
                    until = datetime.date.fromisoformat(str(until).strip())
                except ValueError:
                    until = None
            left = (until - today).days if until else None
            did = str(d.get("id", "?"))
            crits = closing_by_defect.get(did, [])
            out.append((did, detail, because, left, crits))
    return out



def check_placeholders(facts: dict, f: Findings) -> None:
    """Check 10."""
    if norm(facts.get("status")) in ("", "draft"):
        return
    for key in ("owners", "dates", "schedule"):
        node = facts.get(key)
        if not isinstance(node, dict):
            continue
        for sub, val in node.items():
            if str(val).strip() in ("—", "-", "TBD", "?", "xxx", "None", ""):
                f.add(DRIFT, f"{key}.{sub}", f"placeholder {val!r} in a non-draft set",
                      "resolve owners from `git shortlog -sne -- <paths>`, dates from "
                      "the user",
                      "10 placeholders")


DATED_KEY = re.compile(r"[_-]\d{4}[_-]\d{2}[_-]\d{2}$")
HISTORY_NOTE_MAX = 600
# prose the rules require in the registry: never fired on, never descended into
HISTORY_EXEMPT = {"outcome", "correction", "retired_because", "falsified_by", "accepted",
                  "conditions", "claim", "item", "value", "attempts", "rc_deltas"}


def check_history_in_registry(facts: dict, f: Findings) -> None:
    """Check 45. Narrative history inside a registry entry is read twice every round:
    once in `_facts.yml`, once in `_log.md`, which already holds it. Real registries
    reached 307 KB that way (`outcome_2026_09_04:`, a `note:` that tells the story of
    an era). Only fields that are CLEARLY history fire: a key whose name ends in a
    date, and a `note:` over 600 characters. `outcome`, `correction`,
    `retired_because`, `falsified_by`, `accepted.*`, `conditions`, `claim`, `item` and
    `value` are prose the rules require in the registry and are never read here."""
    def size(v: object) -> int:
        return len(v) if isinstance(v, str) else len(json.dumps(v, ensure_ascii=False,
                                                                default=str))

    def walk(label: str, node: object, path: str) -> None:
        if isinstance(node, dict):
            # evidence.md: next to a `correction:` (or a retraction) the long story goes in
            # `note:`; attempts[] is history by design — neither is a note to move
            story_note = any(str(k) == "correction" or str(k).startswith("retracted")
                             for k in node)
            for k, v in node.items():
                key = str(k)
                here = f"{path}.{key}" if path else key
                if key in HISTORY_EXEMPT:
                    continue
                if DATED_KEY.search(key):
                    if isinstance(v, (int, float, bool)) or v is None:
                        continue  # a dated datum (`measured_2026_09_04: 30`) is data, not history
                    f.add(POLISH, label,
                          f"`{here}` is dated history ({size(v)} chars)",
                          "move it verbatim to the `_log.md` round that produced it "
                          "and leave `see: _log.md R<n>` in its place — never delete "
                          "or summarize it (rules.md)",
                          "45 history in registry")
                elif (key == "note" and not story_note and isinstance(v, str)
                      and len(v) > HISTORY_NOTE_MAX):
                    f.add(POLISH, label,
                          f"`{here}` is {len(v)} chars (over {HISTORY_NOTE_MAX})",
                          "move it verbatim to the `_log.md` round that produced it "
                          "and leave `see: _log.md R<n>` in its place — never delete "
                          "or summarize it (rules.md)",
                          "45 history in registry")
                else:
                    walk(label, v, here)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(label, v, f"{path}[{i}]")

    for container, body in facts.items():
        if not isinstance(body, (dict, list)):
            continue
        for name, entry in registry_container_entries(facts, str(container)).items():
            if isinstance(entry, dict):
                walk(f"{container}.{name}", entry, "")


def check_doc_size(in_scope: list[dict], f: Findings) -> None:
    """Check 17."""
    for d in in_scope:
        if not d["exists"]:
            continue
        n = sum(1 for _ in d["path"].open(encoding="utf-8", errors="ignore"))
        if n > 600:
            f.add(DRIFT, d["file"], f"{n} lines — split overdue (>600)",
                  "references/doc-pattern.md §Splitting an oversized doc",
                  "17 doc size")
        elif n > 500:
            f.add(POLISH, d["file"], f"{n} lines — approaching the split threshold",
                  "split now, on the next top-level phase boundary, before more "
                  "cross-refs are written against the current numbering",
                  "17 doc size")


STARTER_PLACEHOLDER = re.compile(r"^<.*>$")


def check_profile_identity(prof: str, spec_dir: Path, repo_root: Path,
                           root_is_real: bool, f: Findings) -> None:
    """Check 15, the two halves that are pure string comparison.

    A profile carries the identity of the checkout it was written for, and a spec
    folder copied between projects brings the profile along. Every `cmd` in the set
    then belongs to a different repo — and every one of them still runs, which is
    why this is a CONTRADICTION and not a note. Same defect class as copying a test
    count out of a sibling spec, one level up.

    An `<angle bracket>` value is an unfilled starter, not a mismatch; check 15's
    last bullet is the one that cares about those, and it cares in the other
    direction (a starter holding a CONCRETE value leaks one project into every
    other)."""
    path = profile_path(prof, spec_dir, repo_root)
    if path is None or not root_is_real:
        # No git root resolved, so `basename` has nothing to say about which
        # checkout this is and a comparison would invent a finding.
        return
    try:
        profile = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return          # the profile's shape is check 19's business, not this one
    if not isinstance(profile, dict):
        return

    declared = str(profile.get("repo") or "").strip()
    if declared and not STARTER_PLACEHOLDER.match(declared) \
            and declared != repo_root.name:
        main = worktree_main_name(repo_root)
        if declared != main:
            here = f"`{repo_root.name}`" + (f" (a worktree of `{main}`)" if main else "")
            f.add(CONTRADICTION, prof,
                  f"`repo: {declared}` but this checkout is {here}",
                  "the profile came from another checkout — almost always a spec folder "
                  "copied between projects with the profile travelling along. Every `cmd` "
                  "in the set now belongs to a different repo and every one of them still "
                  "runs",
                  "15 profile coverage")

    app = str(profile.get("app") or "").strip()
    if not app or STARTER_PLACEHOLDER.match(app):
        return
    try:
        parts = spec_dir.resolve().relative_to(repo_root.resolve()).parts
    except ValueError:
        return          # the spec is not under the repo root; check 20's territory
    if not all(p in parts for p in Path(app).parts):
        f.add(CONTRADICTION, prof,
              f"`app: {app}` does not govern the directory holding this spec "
              f"({'/'.join(parts) or '.'})",
              "the `app_id` is another variant's, so every `how: device` claim in the "
              "set was gathered against the wrong install",
              "15 profile coverage")


def check_profile_and_log(facts: dict, spec_dir: Path, repo_root: Path,
                          root_is_real: bool, f: Findings) -> None:
    """Checks 15 and 16, the parts a program can settle without git plumbing."""
    prof = facts.get("profile")
    if not prof:
        f.add(DRIFT, "_facts.yml", "no `profile:`",
              "every cmd in the set was then invented per feature, and check 1b has "
              "nothing to compare against",
              "15 profile coverage")
    elif profile_path(str(prof), spec_dir, repo_root) is None:
        f.add(CONTRADICTION, "_facts.yml", f"`profile: {prof}` does not resolve",
              "the set moved, the profile came from another checkout, or the path "
              "climbs out of the repo — a profile is read and parsed, so it stays in",
              "15 profile coverage")
    else:
        check_profile_identity(str(prof), spec_dir, repo_root, root_is_real, f)
    if not (spec_dir / "_log.md").is_file():
        f.add(POLISH, "_log.md", "no handoff log",
              "fine for a set that never leaves this session; adding it later costs "
              "the history you already lost",
              "16 handoff log")


def check_log_stage(facts: dict, spec_dir: Path, f: Findings) -> None:
    """Check 16, staging half: a status change with no `Stage:` line recording it."""
    log = spec_dir / "_log.md"
    if not log.is_file():
        return
    status = norm(facts.get("status")) or "draft"
    if status == "draft":
        return
    stages = re.findall(r"^\*\*Stage:\*\*\s*(\S+)\s*(?:→|->)\s*(\S+)",
                        log.read_text(encoding="utf-8"), re.M)
    if not stages:
        f.add(DRIFT, "_log.md", f"`status: {status}` but the log records no `Stage:` "
              "transition",
              "a stage transition puts docs into audit scope and unlocks `implement`; "
              "unrecorded, it is indistinguishable from a typo in the registry. The "
              "entry that flipped it carries, on its own line, exactly: "
              f"`**Stage:** <previous status> → {status} — <who confirmed, and when>`",
              "16 handoff log")
    elif stages[-1][1].strip("`") != status:
        f.add(DRIFT, "_log.md",
              f"last recorded transition ends at `{stages[-1][1]}` but `status:` is "
              f"`{status}`",
              "append the entry that performed the change, with the line "
              f"`**Stage:** {stages[-1][1].strip('`')} → {status} — <who confirmed, "
              "and when>`",
              "16 handoff log")


# --------------------------------------------------------------------------
# the registry against the world — checks 37-43, and check 16's mechanical half
#
# Every check above compares the registry with the documents, or the registry with
# itself. A set can pass all of them and be wrong about the tree it describes: ten
# components built, tested and deployed sat outside `changes[]` for fifteen rounds
# of a real set, and every audit in between came back `0 contradictions, 0 drift`.
# Self-consistent and wrong about the world is the exact failure this skill exists
# to prevent, one level up from where it used to look.
# --------------------------------------------------------------------------

LIST_ID_CONTAINERS = ("defects", "alternatives", "acceptance", "changes")
DEFECT_STATUSES = {"open", "fixed", "dead"}
# Every field that says "this entry moved on this date". Check 42 dates a doc
# against them; check 41 resolves a dated provisional marker against them.
MOVED_ON_FIELDS = ("built_on", "revised_on", "corrected_on", "retracted_on",
                   "retired_on", "verified_on", "reviewed_on")


def to_date(value) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", str(value or ""))
    if not m:
        return None
    try:
        return datetime.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def moved_on(entry) -> list[tuple[str, datetime.date]]:
    """-> [(field, date)] for every date on which this entry changed."""
    if not isinstance(entry, dict):
        return []
    out = []
    for field in MOVED_ON_FIELDS:
        d = to_date(entry.get(field))
        if d:
            out.append((field, d))
    ev = entry.get("evidence")
    if isinstance(ev, dict):
        d = to_date(ev.get("date"))
        if d:
            out.append(("evidence.date", d))
    return out


def check_unique_ids(facts: dict, f: Findings) -> None:
    """Check 37. Two criteria written in R3 were removed in R5, with a decision
    saying they come back verbatim if it reopens. In R21 the same ids went to two
    new criteria. Caught by reading a doc, not by the audit — and if the decision
    reopens, a recovered criterion silently means something else.

    With `status: retired` a retired entry stays in its list, so reusing its id is
    a duplicate and this check sees it. An id deleted before that field existed has
    no entry left to collide with, which is what `reserved_ids:` is for."""
    seen: dict[str, list[str]] = {}
    for key in LIST_ID_CONTAINERS:
        ids = [str(e["id"]) for e in facts.get(key) or []
               if isinstance(e, dict) and e.get("id") is not None]
        for i in sorted({i for i in ids if ids.count(i) > 1}):
            f.add(CONTRADICTION, f"{key}.{i}",
                  f"id used by {ids.count(i)} entries",
                  "an id names ONE entry for the life of the set. A retired or "
                  "retracted id stays reserved — give the new entry the next free "
                  "number",
                  "37 registry ids unique")
        for i in set(ids):
            seen.setdefault(i, []).append(key)
    for i, keys in sorted(seen.items()):
        if len(keys) > 1:
            f.add(CONTRADICTION, f"{keys[0]}.{i}",
                  f"id also used under {', '.join(k + ':' for k in keys[1:])}",
                  "a bare `depends_on: [" + i + "]` can no longer say which one it "
                  "means — rename one of them",
                  "37 registry ids unique")

    reserved = facts.get("reserved_ids")
    if reserved is None:
        return
    if not isinstance(reserved, dict):
        f.add(DRIFT, "reserved_ids", "not a mapping",
              "`reserved_ids: { AC21: '<why it is reserved>' }` — the reason is what "
              "lets someone decide later whether it may ever be freed",
              "37 registry ids unique")
        return
    for rid, why in reserved.items():
        if not str(why or "").strip():
            f.add(DRIFT, f"reserved_ids.{rid}", "reserved with no reason",
                  "say why it is reserved and what would bring it back",
                  "37 registry ids unique")
        for key in seen.get(str(rid), ()):
            f.add(CONTRADICTION, f"{key}.{rid}",
                  f"reuses `{rid}`, which `reserved_ids:` holds for another entry",
                  "give this entry the next free number — a reserved id comes back "
                  "only as the entry it was reserved for",
                  "37 registry ids unique")


def source_tree_files(facts: dict, repo_root: Path, f: Findings,
                      where: WorkTree | None = None) -> set[str] | None:
    """-> repo-relative paths `source_tree.globs` selects, minus declared exclusions.
    None when the set declares no source tree. Read from `where` — the spec branch
    when the checkout is on another one (`spec_tree`)."""
    where = where or WorkTree(repo_root)
    tree = facts.get("source_tree")
    if not tree:
        return None
    if not isinstance(tree, dict) or not tree.get("globs"):
        f.add(DRIFT, "source_tree", "declared with no `globs:`",
              "`source_tree: { globs: ['src/**/*.ts'], exclude: [...] }`",
              "38 source tree vs changes[]")
        return None
    files: set[str] = set()
    for pattern in as_list(tree.get("globs")):
        pattern = str(pattern).strip()
        if not pattern or pattern.startswith("/") or ".." in Path(pattern).parts:
            f.add(DRIFT, "source_tree.globs", f"`{pattern}` escapes the checkout",
                  "globs are repo-relative, and a registry path is input — keep it "
                  "inside the repo",
                  "38 source tree vs changes[]")
            continue
        files |= where.glob(pattern)
    for ex in as_list(tree.get("exclude")):
        glob = ex.get("glob") if isinstance(ex, dict) else ex
        because = ex.get("because") if isinstance(ex, dict) else None
        if not str(because or "").strip():
            f.add(DRIFT, f"source_tree.exclude `{glob}`", "excluded with no `because:`",
                  "an exclusion is a decision about scope; one with no reason cannot "
                  "be revisited and quietly grows to cover whatever is inconvenient",
                  "38 source tree vs changes[]")
        if glob:
            files = {x for x in files if not fnmatch_path(x, str(glob))}
    return files


def fnmatch_path(path: str, pattern: str) -> bool:
    """Repo-relative glob match where `**/` spans any number of directories,
    including none — the same reading `Path.glob` gives the include side."""
    rx = re.escape(pattern).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*")
    rx = rx.replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
    return re.fullmatch(rx, path) is not None


def change_paths(facts: dict) -> list[tuple[dict, str]]:
    out = []
    for e in facts.get("changes") or []:
        if not isinstance(e, dict) or norm(e.get("where")) == "external":
            continue
        raw = str(e.get("file") or e.get("path") or "").strip().strip("/")
        if raw:
            out.append((e, raw))
    return out


def check_source_coverage(facts: dict, repo_root: Path, status_rank: int,
                          f: Findings, tree: WorkTree | None = None) -> None:
    """Check 38. `changes[]` is what `review` sweeps and what `implement` writes
    phases against. A file the registry does not know is outside both: the gap
    sweep could not have found a hazard in it, and nothing said so.

    Real case: ten components —
    built, tested, deployed to the device — had no `changes[]` entry for fifteen
    rounds. Check 7 compares `changes[]` against the DOCUMENTS, by hand; nothing
    compared it against the disk.

    The set declares which part of the tree it owns, positively (`globs:`), because
    in a repo shared by several features "every file" is not this set's scope. A
    file under a `changes[].file` that is a directory counts as covered."""
    built = any(e.get("built_on") for e, _ in change_paths(facts))
    if not facts.get("source_tree") and status_rank < STATUS_RANK["implementing"] \
            and not built:
        return        # nothing is built yet, so the tree cannot be ahead of the plan
    files = source_tree_files(facts, repo_root, f, tree)
    if files is None:
        if any(norm(e.get("kind")) == "planned" for e, _ in change_paths(facts)):
            f.add(POLISH, "_facts.yml", "no `source_tree:` — nothing compares "
                  "`changes[]` against the files that exist",
                  "declare the globs this set owns: `source_tree: { globs: "
                  "['src/**/*.ts'] }`. Without it a component built and never "
                  "registered is invisible to `review` and to `implement`",
                  "38 source tree vs changes[]")
        return
    declared = [p for _, p in change_paths(facts)]
    for path in sorted(files):
        if any(path == d or path.startswith(d + "/") for d in declared):
            continue
        f.add(DRIFT, path, "exists under `source_tree:`"
              + (f" at `{tree.label}`" if tree and tree.label else "")
              + " and no `changes[]` entry names it",
              "register it (`kind: planned` + `built_on:`), or exclude it with a "
              "`because:` — unregistered, `review` never sweeps it",
              "38 source tree vs changes[]")


def check_built_state(facts: dict, repo_root: Path, status_rank: int,
                      f: Findings, tree: WorkTree | None = None) -> None:
    """Check 39. `kind:` is intent — planned, deferred, moved out. After thirty
    rounds a real registry could not answer "what is done?", so its author invented
    `built:` and then missed it on two entries that were built: a report counted 18
    components where there were 20. `built_on:` is the field; this check reads it
    against the tree in the direction check 38 does not — the spec branch when the
    checkout is on another one."""
    tree = tree or WorkTree(repo_root)
    changes = change_paths(facts)
    adopted = any(e.get("built_on") for e, _ in changes)
    unbuilt = []
    for e, raw in changes:
        cid = str(e.get("id") or raw)
        kind = norm(e.get("kind"))
        built = e.get("built_on")
        if built is None:
            if kind == "planned":
                unbuilt.append(cid)
            continue
        if to_date(built) is None:
            f.add(DRIFT, f"changes.{cid}", f"`built_on: {built!r}` is not a date",
                  "YYYY-MM-DD — the round goes in `built_in:` if you want it",
                  "39 changes[] built state")
        if kind in ("deferred", "moved_out"):
            f.add(DRIFT, f"changes.{cid}",
                  f"`built_on:` on a `kind: {kind}` entry",
                  "either it was built and the lifecycle moved — say so in `kind:` — "
                  "or `built_on:` is wrong",
                  "39 changes[] built state")
            continue
        # From `implementing` on, check 20 already reports the missing file.
        target = confined(repo_root, raw)
        if status_rank < STATUS_RANK["implementing"] and target is not None \
                and not tree.exists(target):
            f.add(CONTRADICTION, f"changes.{cid}",
                  f"`built_on: {built}` but `{raw}` does not exist"
                  + (f" at `{tree.label}`" if tree.label else ""),
                  "a built component has a file — fix the path, or clear `built_on:`",
                  "39 changes[] built state")
    if adopted and status_rank < STATUS_RANK["implementing"]:
        f.add(DRIFT, "status", f"`status: {facts.get('status')}` while "
              f"{sum(1 for e, _ in changes if e.get('built_on'))} `changes[]` "
              "entries carry `built_on:`",
              "code exists, so the set is `implementing` — flip it and record the "
              "`Stage:` line. Below it, checks 20 and 38 still treat every file as "
              "one the set has not written yet",
              "39 changes[] built state")
    if norm(facts.get("status")) != "shipped" or not unbuilt:
        return
    if not adopted:
        f.add(DRIFT, "changes", f"`status: shipped` and no entry carries `built_on:` "
              f"({len(unbuilt)} planned)",
              "the registry cannot say what was built, so neither can anything that "
              "reads it — date each planned entry that landed",
              "39 changes[] built state")
        return
    for cid in unbuilt:
        f.add(DRIFT, f"changes.{cid}", "`kind: planned` with no `built_on:` in a "
              "shipped set",
              "it landed (date it), or it did not (`kind: deferred` / `moved_out`)",
              "39 changes[] built state")


def revision_number(tag) -> int | None:
    m = re.fullmatch(r"\s*v?(\d+)(?:\.\d+)*\s*", str(tag))
    return int(m.group(1)) if m else None


def next_revision_tag(facts: dict) -> tuple[str, str | None]:
    """-> (the next `v<n>` after the highest numbered tag in `dates.revisions`, that
    tag). Real case: an agent wrote `v6` in a changelog while the registry was at
    `v7`; check 40 caught it a round later. Asking is cheaper than being caught."""
    dates = facts.get("dates") if isinstance(facts.get("dates"), dict) else {}
    tags = [str(r.get("tag")) for r in dates.get("revisions") or []
            if isinstance(r, dict) and revision_number(r.get("tag")) is not None]
    if not tags:
        return "v1", None
    last = max(reversed(tags), key=revision_number)   # v1, v1.1, v1.2 -> v1.2
    return f"v{revision_number(last) + 1}", last


CHANGELOG_HEADING = re.compile(r"^##\s+(changelog|historial|registro de cambios)\b",
                               re.I | re.M)
CHANGELOG_ENTRY = re.compile(
    r"^(?:#{3,4}\s+(?P<d1>\d{4}-\d{2}-\d{2})\s*[—–-]+\s*`?(?P<t1>[\w.]+)`?"
    r"|\|\s*`?(?P<t2>[\w.]+)`?\s*\|\s*(?P<d2>\d{4}-\d{2}-\d{2})\s*\|"
    r"|\|\s*(?P<d3>\d{4}-\d{2}-\d{2})\s*\|\s*`?(?P<t3>[\w.]+)`?\s*\|)", re.M)


def changelog_entries(text: str) -> list[tuple[int, str, str]]:
    """-> [(line, tag, date)] inside the doc's `## Changelog` section, in order."""
    m = CHANGELOG_HEADING.search(text)
    if not m:
        return []
    start = m.end()
    nxt = re.search(r"^##\s", text[start:], re.M)
    body = text[start:start + nxt.start()] if nxt else text[start:]
    base = text[:start].count("\n") + 1
    out = []
    for e in CHANGELOG_ENTRY.finditer(blank_fences(body)):
        tag = e.group("t1") or e.group("t2") or e.group("t3")
        date = e.group("d1") or e.group("d2") or e.group("d3")
        out.append((base + body[:e.start()].count("\n"), tag.rstrip(":"), date))
    return out


def check_revision_order(facts: dict, prose: dict[str, str], f: Findings) -> None:
    """Check 40. The registry lists `dates.revisions[]` oldest first; every doc's
    changelog lists them newest first. The two orders are opposite by design, and
    that is the trap: the natural anchor for inserting a revision is the most
    recent tag, and prepending there is right in one file and inverts the other.
    Real case: it happened three times in one set, each caught by reading.

    Also settles the half of check 2 a program can: a changelog entry must carry
    the SAME date the registry gives its tag."""
    revs = ((facts.get("dates") or {}) if isinstance(facts.get("dates"), dict)
            else {}).get("revisions") or []
    revs = [r for r in revs if isinstance(r, dict) and r.get("tag") is not None]
    tags = [str(r["tag"]) for r in revs]
    for t in sorted({t for t in tags if tags.count(t) > 1}):
        f.add(CONTRADICTION, f"dates.revisions {t}", f"tag used {tags.count(t)} times",
              "a tag names one revision", "40 revision order")
    for prev, cur in zip(revs, revs[1:]):
        pd, cd = to_date(prev.get("date")), to_date(cur.get("date"))
        pn, cn = revision_number(prev["tag"]), revision_number(cur["tag"])
        if (pd and cd and cd < pd) or (pn is not None and cn is not None and cn <= pn):
            f.add(DRIFT, f"dates.revisions {cur['tag']}",
                  f"listed after `{prev['tag']}` but older than it",
                  "`dates.revisions[]` is OLDEST first — the docs' changelogs are the "
                  "ones that run newest first. Append new revisions at the end",
                  "40 revision order")
    # Age by date, then by the tag's number — never by position in the registry,
    # which may itself be the inverted list.
    age = {str(r["tag"]): (to_date(r.get("date")) or datetime.date.min,
                           revision_number(r["tag"]) or 0) for r in revs}
    dates = {str(r["tag"]): to_date(r.get("date")) for r in revs}
    for doc, text in prose.items():
        entries = [(ln, t, d) for ln, t, d in changelog_entries(text) if t in age]
        for (_, pt, _), (ln, t, _) in zip(entries, entries[1:]):
            if age[t] >= age[pt]:
                f.add(DRIFT, f"{doc}:{ln}",
                      f"changelog lists `{t}` after `{pt}`, but `{t}` is not older",
                      "doc changelogs run NEWEST first — the opposite of "
                      "`dates.revisions[]`. Move the entry above its predecessor",
                      "40 revision order")
        for ln, t, d in entries:
            if dates.get(t) and to_date(d) != dates[t]:
                f.add(CONTRADICTION, f"{doc}:{ln}",
                      f"`{t}` dated {d}, the registry dates it {dates[t]}",
                      "the changelog spine is shared: same tag, same date",
                      "40 revision order")


PROVISIONAL = re.compile(
    r"\[PROVISIONAL:\s*([A-Za-z_][\w.]*)(?:\s+(\d{4}-\d{2}-\d{2}))?\s*\]")


def resolve_marker_ref(facts: dict, ref: str):
    """-> (label, entry) or (ref, None)."""
    parsed = parse_ref(ref)
    if parsed:
        return f"{parsed[0]}.{parsed[1]}", registry_entry(facts, *parsed)
    if ref in facts and isinstance(facts.get(ref), dict):
        return ref, facts[ref]                    # e.g. tests_baseline
    owner = registry_ids(facts).get(ref)
    if owner:
        return f"{owner}.{ref}", registry_entry(facts, owner, ref)
    return ref, None


def settled_state(entry: dict) -> str | None:
    """What makes a provisional sentence due for rewriting, without a date."""
    if is_retracted(entry):
        return "retracted"
    st = norm(entry.get("status"))
    if st in ("dead", "fixed", "approved", "retired"):
        return f"`status: {st}`"
    if entry.get("built_on"):
        return f"built {entry['built_on']}"
    if norm(entry.get("basis")) == "measured":
        return "`basis: measured`"
    return None


def check_provisional_markers(facts: dict, prose: dict[str, str],
                              f: Findings) -> None:
    """Check 41. `sync` propagates VALUES. A sentence that was true when written —
    "the repository contains no application code", "no test has run here" — has no
    value to propagate, so it stays true on the page for as long as nobody rereads
    it. Real case: fifteen rounds, in the mock preamble of a test doc, while 133
    tests existed.

    A sentence written against a state the author KNOWS will change says so:
    `[PROVISIONAL: <registry ref> YYYY-MM-DD]`. The ref is what will settle it, the
    date is when it was written. The marker becomes a finding the moment the ref
    moves past that date — built, measured, revised, retired — or reaches a state
    that settles it outright. Without a date it fires on the settled state alone."""
    for doc, text in prose.items():
        clean = blank_fences(text)
        for m in PROVISIONAL.finditer(clean):
            ln = clean[:m.start()].count("\n") + 1
            label, entry = resolve_marker_ref(facts, m.group(1))
            if not isinstance(entry, dict):
                f.add(DRIFT, f"{doc}:{ln}",
                      f"`[PROVISIONAL: {m.group(1)}]` names nothing in the registry",
                      "point it at the entry whose change will make the sentence "
                      "false — `changes.C1`, `tests_baseline`, `defects.D3`",
                      "41 provisional prose")
                continue
            written = to_date(m.group(2))
            state = settled_state(entry)
            final = state and not state.startswith(("built", "`basis"))
            why = state if written is None or final else None
            if why is None:
                later = [(fld, d) for fld, d in moved_on(entry) if d > written]
                if later:
                    fld, d = max(later, key=lambda x: x[1])
                    why = f"`{fld}: {d}`, after the marker's {written}"
            if why:
                f.add(DRIFT, f"{doc}:{ln}",
                      f"provisional on `{label}`, which has since moved ({why})",
                      "reread the paragraph against what is true now, rewrite it, "
                      "and drop the marker",
                      "41 provisional prose")


def citing_pattern(container: str, key: str) -> re.Pattern:
    if container in LIST_ID_CONTAINERS:
        return re.compile(r"(?<![\w.])%s(?![\w])" % re.escape(key))
    return re.compile(r"(?<![\w])%s\.%s(?![\w])" % (re.escape(container),
                                                     re.escape(key)))


def check_doc_freshness(facts: dict, prose: dict[str, str], status_rank: int,
                        c: Candidates) -> None:
    """Check 42, a candidate generator. A document regenerated on a date is right
    about the registry AS OF that date; every entry it cites that moved afterwards
    is a sentence that may now be false. Real case: the document handed to an
    external reviewer went 31 rounds untouched and carried five false claims, one
    of them contradicting a measurement in its own registry.

    Candidate, not finding: most sentences citing a moved entry are still true —
    a component that got built is still the component the doc describes. Which
    ones are not is a reading, and the list is what makes the reading short."""
    docs = [d for d in facts.get("docs") or [] if isinstance(d, dict)]
    moved: list[tuple[str, re.Pattern, list[tuple[str, datetime.date]]]] = []
    for container in ID_CONTAINERS:
        for key, entry in registry_container_entries(facts, container).items():
            dates = moved_on(entry)
            if dates:
                moved.append((f"{container}.{key}", citing_pattern(container, key),
                              dates))
    if not moved:
        return
    for d in docs:
        name = str(d.get("file") or "")
        if name not in prose:
            continue
        stamp = to_date(d.get("regenerated_on"))
        if stamp is None:
            if status_rank >= STATUS_RANK["implementing"]:
                c.add("42", name, "no `regenerated_on:` in `docs[]` — this doc cannot "
                      "be dated against the entries it cites")
            continue
        text = blank_fences(prose[name])
        hits = []
        for label, pat, dates in moved:
            newer = [(fld, dt) for fld, dt in dates if dt > stamp]
            if newer and pat.search(text):
                fld, dt = max(newer, key=lambda x: x[1])
                hits.append((dt, f"{label} ({fld} {dt})"))
        # Most recent first: the entry that moved last is the likeliest to have
        # left a sentence behind, and the list is truncated.
        hits = [h for _, h in sorted(hits, key=lambda x: x[0], reverse=True)]
        if hits:
            shown = ", ".join(hits[:8]) + (f", +{len(hits) - 8} more"
                                           if len(hits) > 8 else "")
            c.add("42", name, f"regenerated {stamp}; cites {len(hits)} entr"
                  f"{'y' if len(hits) == 1 else 'ies'} that moved since: {shown}")


def check_tests_doc_decisions(facts: dict, prose: dict[str, str],
                              c: Candidates) -> None:
    """Check 49, candidates. Check 42 dates the entries a doc cites; a decision the
    doc never cites is invisible to it. Real case: twelve decisions sat in the
    registry for several rounds with no test or E2E prose in the tests doc. Lists the
    decisions dated (`date:` / `revised_on:`) after the tests doc's
    `regenerated_on:` that it does not name, bare or as `decisions.<key>`. Some
    decisions need no test (an owner, a name): `untested_because:` says so once."""
    decisions = facts.get("decisions")
    if not isinstance(decisions, dict) or not decisions:
        return
    for d in facts.get("docs") or []:
        if not isinstance(d, dict) or norm(d.get("role")) != "tests":
            continue
        name = str(d.get("file") or "")
        stamp = to_date(d.get("regenerated_on"))
        if name not in prose or stamp is None:
            continue        # no date: check 42 already asks for one
        text = blank_fences(prose[name])
        hits = []
        for key, e in decisions.items():
            if not isinstance(e, dict) or e.get("untested_because") \
                    or e.get("retired_on") \
                    or norm(e.get("status")) in ("superseded", "retired", "cancelled", "dead"):
                continue
            when = max((dt for dt in (to_date(e.get("date")), to_date(e.get("revised_on")))
                        if dt), default=None)
            if when is None or when <= stamp:
                continue
            k = re.escape(str(key))
            # bare only for a key that reads as an id (`DEC19`, `scope_trimmed`): a
            # number would match "Section 5", and `retry` must not match `retry-policy`
            bare = (r"(?<![\w.-])%s(?![\w-])|" % k) if not str(key).isdigit() else ""
            if re.search(bare + r"(?<![\w])decisions\.%s(?![\w-])" % k, text):
                continue
            hits.append((when, f"{key} ({when})"))
        hits = [h for _, h in sorted(hits, key=lambda x: x[0], reverse=True)]
        if hits:
            shown = ", ".join(hits[:8]) + (f", +{len(hits) - 8} more"
                                           if len(hits) > 8 else "")
            c.add("49", name, f"regenerated {stamp}; {len(hits)} decision"
                  f"{'' if len(hits) == 1 else 's'} dated since that it never names: "
                  f"{shown}")


def check_contract_code(facts: dict, repo_root: Path, f: Findings,
                        c: Candidates, tree: WorkTree | None = None) -> None:
    """Check 43. Check 3 compares `contracts.*` with prose; nothing compared it with
    the code that reads the payload at runtime. A field could be added to the
    registry and to seven documents and still be missing from the validator — the
    first symptom an `undefined` three phases away from the cause.

    `validated_in:` names the file that checks the contract. The field-name search
    is a grep, never an execution, and it produces candidates: a validator that
    loops over a list built elsewhere names no field at all and is still correct.
    The real bridge is a contract parity test in the repo (references/
    implementable.md §Contract parity); this points at where one is missing."""
    tree = tree or WorkTree(repo_root)
    node = facts.get("contracts")
    if not isinstance(node, dict):
        return
    blocks = contract_blocks(facts)
    for cid, entry in node.items():
        if not isinstance(entry, dict) or not entry.get("validated_in"):
            continue
        fields: set[str] = set()
        for label, keys in blocks:
            if label == f"contracts.{cid}" or label.startswith(f"contracts.{cid}."):
                fields |= keys
        for raw in as_list(entry.get("validated_in")):
            raw = str(raw).split(":")[0].strip()
            target = confined(repo_root, raw)
            if target is None or not tree.is_file(target):
                f.add(CONTRADICTION, f"contracts.{cid}",
                      f"`validated_in: {raw}` does not resolve to a file in the repo"
                      + (f" at `{tree.label}`" if tree.label else ""),
                      "point it at the validator that reads this payload at runtime",
                      "43 contract vs code")
                continue
            code = tree.read_text(target)
            missing = sorted(k for k in fields
                             if not re.search(r"(?<![\w])%s(?![\w])" % re.escape(k),
                                              code))
            if missing:
                c.add("43", f"contracts.{cid}",
                      f"{raw} never names {', '.join(f'`{k}`' for k in missing)}")


_OPEN_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
# a pre-change marker OPENS the line (`antes:`, `before:` — implementable.md); a word in
# the middle ("el finally actual", "release the lock before returning") or inside a path
# (`old-api.ts`) is not one: review of v1.26 found both silencing the real case
_PRE_CHANGE_RE = re.compile(r"^\W*(antes|before|old)\b\s*[:(]", re.I)
_ELISION_RE = re.compile(r"^(\.{3}|…)$")
# comment prefixes depend on the language: `#define`, `#[derive]`, `#count`, CSS `--var`
# and shell `--force` are code
_SLASH_LANGS = {"js", "jsx", "ts", "tsx", "mjs", "cjs", "java", "kt", "kotlin", "swift", "go",
                "c", "h", "cpp", "cc", "hpp", "cs", "rs", "rust", "dart", "scala", "php",
                "javascript", "typescript", "css", "scss", "less", "jsonc"}
_HASH_LANGS = {"py", "python", "sh", "bash", "zsh", "shell", "yaml", "yml", "rb", "ruby",
               "toml", "ini", "conf", "cfg", "dockerfile", "make", "makefile", "r", "pl",
               "perl", "properties", "env", "gitignore"}
_DASH_LANGS = {"sql", "lua", "hs", "haskell"}
# data/config files: an excerpt of keys is normal there, so lines that are all present but
# spread are not stale; in code the same shape hides reorderings and removed lines
_DATA_LANGS = {"json", "jsonc", "yaml", "yml", "toml", "ini", "env", "properties", "xml",
               "plist", "conf", "cfg"}


def _comment_prefixes(lang: str) -> tuple[str, ...]:
    lang = lang.lower().lstrip(".")
    if lang in _SLASH_LANGS:
        return ("//", "/*", "*/", "* ") if lang not in ("css", "scss", "less") else ("/*", "*/", "* ")
    if lang in _HASH_LANGS:
        return ("# ", "#\t") if lang not in ("yaml", "yml", "toml", "ini", "conf", "cfg") else ("#",)
    if lang in _DASH_LANGS:
        return ("--",)
    return ()


def _code_fences(text: str):
    """-> (opening lineno, info string, body lines, nearest non-empty line above).
    Unlike `iter_fences` the info string is kept whole (`ts src/x.ts`, `ts title=
    src/x.ts`), because that is where a block names its file."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = _OPEN_FENCE_RE.match(lines[i])
        if not m:
            i += 1
            continue
        mark, info = m.group(1), m.group(2).strip()
        close = re.compile(r"^\s*%s{%d,}\s*$" % (re.escape(mark[0]), len(mark)))
        j = i + 1
        while j < len(lines) and not close.match(lines[j]):
            j += 1
        above = ""
        for k in range(i - 1, -1, -1):
            if lines[k].strip():
                above = lines[k]
                break
        yield i + 1, info, lines[i + 1:j], above
        i = j + 1


def _code_segments(lines: list[str], lang: str = "") -> list[list[str]]:
    """Check 46's normal form: stripped, no empty lines, no comment-only lines. An
    elision marker (`...`, `…`) ends a segment instead of vanishing, because what it
    stands for is code the block chose not to show."""
    segs: list[list[str]] = [[]]
    for raw in lines:
        line = raw.strip()
        # a comment that elides (`// … body identical to X`, `# ... rest`) stands for
        # omitted code exactly like a bare `…`: it splits, it does not vanish
        prefixes = _comment_prefixes(lang)
        is_comment = bool(prefixes) and (line.startswith(prefixes) or line in ("#", "*", "//"))
        elides = is_comment and ("…" in line or "..." in line)
        if not line or (is_comment and not elides):
            continue
        if elides or _ELISION_RE.match(line):
            if segs[-1]:
                segs.append([])
            continue
        segs[-1].append(line)
    return [s for s in segs if s]


# an in-block marker is a comment that is ONLY the marker (`// antes`, `// before:`,
# `# antes (:1-2)`), never a comment that happens to start with the word
# (`// before returning, free the lock`)
_IN_BLOCK_BEFORE = re.compile(r"^\s*(?://|#|/\*|--)\s*(antes|before|old)\s*(?:\([^)]*\))?\s*:?\s*(?:\*/)?\s*$", re.I)
_IN_BLOCK_AFTER = re.compile(r"^\s*(?://|#|/\*|--)\s*(despu[eé]s|after|new|nuevo|ahora|now)\s*(?:\([^)]*\))?\s*:?\s*(?:\*/)?\s*$", re.I)


def _after_part(body: list[str]) -> list[str] | None:
    """A block that shows before AND after inside itself (`// antes` … `// después`):
    only the after part can match the tree. A `// antes` with no after marker is all
    pre-change state -> None (skip). No markers -> the block as is."""
    if not any(_IN_BLOCK_BEFORE.match(l) for l in body):
        return body
    for i in range(len(body) - 1, -1, -1):
        if _IN_BLOCK_AFTER.match(body[i]):
            return body[i + 1:]
    return None


def _in_order_window(flat: list[str], seg: list[str]) -> int | None:
    """Start of a compact region where the segment's lines appear in order with only a
    few lines inserted between them (the R44 shape: a guard line added to the code that
    the doc never got), or None when its lines are spread across the file."""
    slack = max(3, len(seg) // 2)
    for i, line in enumerate(flat):
        if line != seg[0]:
            continue
        k, j = 1, i + 1
        while k < len(seg) and j < len(flat) and j - i < len(seg) + slack:
            if flat[j] == seg[k]:
                k += 1
            j += 1
        if k == len(seg):
            return i
    return None


def _path_tokens(info: str) -> list[str]:
    out = []
    for tok in info.split():
        tok = re.sub(r"^(?:title|file|filename|path)=", "", tok).strip("\"'")
        if "/" in tok or "." in tok:
            out.append(tok)
    return out


def check_doc02_code_drift(facts: dict, prose: dict[str, str], in_scope: list[dict],
                           status_rank: int, repo_root: Path, c: Candidates,
                           tree: WorkTree | None = None) -> None:
    """Check 46, a candidate generator. Real case: the code was fixed in the repo and
    doc 02c still taught the old `finally` without the guard; whoever rebuilt from
    the doc reintroduced the bug. Doc 02 must stay paste-ready, so its blocks are
    never replaced by `path:line` anchors; the content is compared offline instead.

    Runs only once the set is `implementing` or `shipped`. A fenced block in a doc
    whose id starts with `02` is checked only when it names exactly ONE file that
    exists in the tree: a path in the fence info string, or — failing that — exactly
    one existing backticked path on the nearest non-empty line above. `diff` blocks
    and blocks introduced by antes / before / old / actual / current show the
    pre-change state on purpose and are skipped.

    Compared on normal form (stripped lines; no blank or comment-only lines; elision
    markers split the block into segments). Candidate when a segment is not a
    contiguous run of the file, in order, or when under 60% of the block's lines
    appear in the file at all. Fewer than 3 lines: skipped. Read-only; each file is
    read once."""
    if status_rank < STATUS_RANK["implementing"]:
        return
    tree = tree or WorkTree(repo_root)
    cache: dict[str, tuple[list[str], set[str]]] = {}

    def resolve(raw: str) -> str | None:
        raw = re.sub(r":\d+(?:-\d+)?$", "", raw.strip())
        if not raw or " " in raw:
            return None
        target = confined(repo_root, raw)
        return raw if target is not None and tree.is_file(target) else None

    def load(rel: str) -> tuple[list[str], set[str]]:
        if rel not in cache:
            text = tree.read_text(confined(repo_root, rel))
            ext = Path(rel).suffix.lstrip(".") or Path(rel).name.lower()
            flat = [ln for seg in _code_segments(text.splitlines(), ext) for ln in seg]
            cache[rel] = (flat, set(flat))
        return cache[rel]

    def match(rel: str, segs: list[list[str]], n: int, data: bool = False,
              strict: bool = False) -> tuple[bool, int, str | None]:
        """(matches, lines found anywhere, first missing line) of a block against a file.
        `data`: a config/data block, where an excerpt of keys is normal. `strict`: only a
        contiguous run counts (used for the changes[] alternative)."""
        flat, have = load(rel)
        found = sum(1 for s in segs for ln in s if ln in have)
        contiguous, pos, first_missing = True, 0, None
        for seg in segs:
            at = next((i for i in range(pos, len(flat) - len(seg) + 1)
                       if flat[i:i + len(seg)] == seg), None)
            if at is None:
                contiguous = False
                first_missing = next((ln for ln in seg if ln not in have), None)
                if first_missing is None:
                    # every line exists somewhere: report where the run breaks
                    best = max(
                        (next((k for k in range(len(seg))
                              if i + k >= len(flat) or flat[i + k] != seg[k]),
                              len(seg) - 1)
                         for i in range(len(flat))), default=0)
                    first_missing = seg[min(best, len(seg) - 1)]
                break
            pos = at + len(seg)
        if contiguous and found / n >= 0.6:
            return True, found, None
        if strict:
            return False, found, first_missing
        if data and found == n:
            # every line exists but spread across the file: an excerpt (keys of a JSON, a
            # few lines from far apart), not a region that changed — real sets had dozens
            return True, found, None
        if first_missing is None:
            first_missing = next((ln for s in segs for ln in s if ln not in have),
                                 segs[0][0])
        return False, found, first_missing

    changed_files = sorted({r for r in (resolve(str(ch.get("file") or ""))
                                        for ch in facts.get("changes") or []
                                        if isinstance(ch, dict)) if r})

    for entry in in_scope:
        if not entry["id"].startswith("02") or entry["file"] not in prose:
            continue
        doc = entry["file"]
        for lineno, info, body, above in _code_fences(prose[doc]):
            lang = info.split()[0].lower() if info.split() else ""
            # an untagged fence (or text/log/console) is output or prose, not code: real
            # case, a block of `[DIAG-GAU] …` log lines was matched against babel.config.js
            # because the paragraph above named it in passing
            if lang in ("", "text", "txt", "log", "console", "output", "plaintext",
                        "shell-session", "sh-session"):
                continue
            plain_above = re.sub(r"`[^`]*`", "", above)
            if lang in ("diff", "patch") or _PRE_CHANGE_RE.search(" ".join(info.split()[1:])) \
                    or _PRE_CHANGE_RE.search(plain_above):
                continue
            tokens = _path_tokens(info)
            source = tokens if tokens else re.findall(r"`([^`\n]+)`", above)
            named = {r for r in map(resolve, source) if r}
            if len(named) != 1:
                continue
            rel = next(iter(named))
            body = _after_part(body)
            if body is None:
                continue
            segs = _code_segments(body, lang)
            n = sum(len(s) for s in segs)
            if n < 3:
                continue
            ext = Path(rel).suffix.lstrip(".").lower()
            ok, found, first_missing = match(rel, segs, n,
                                             data=lang in _DATA_LANGS or ext in _DATA_LANGS)
            if ok:
                continue
            # the line above may name the SOURCE of a move ("the block of Layout.js moves
            # to the hook, with this signature") while the block shows the destination:
            # a block matching another file the registry declares in changes[] is not stale
            if any(match(other, segs, n, strict=True)[0]
                   for other in changed_files if other != rel):
                continue
            c.add("46", f"{doc}:{lineno}",
                  f"block for `{rel}` no longer matches the tree ({found}/{n} lines "
                  f"found; first missing: `{first_missing[:60]}`) — update the "
                  "block from the code, or mark it as the pre-change state")


def check_defect_status_vocabulary(facts: dict, f: Findings) -> None:
    """Check 27's precondition. The cascade reads `status: dead` and nothing else,
    so a defect closed with any other word is closed where no rule can see it.
    Real case: six defects closed as `status: resolved` — two of them FALSE, one
    with a whole component deferred on it — and not one dependant was revisited,
    because `resolved` matched no rule. Same failure as §Enum fields: a gate that
    fails open reads as a pass."""
    for e in facts.get("defects") or []:
        if not isinstance(e, dict) or e.get("status") is None:
            continue
        st = norm(e.get("status"))
        if st not in DEFECT_STATUSES:
            f.add(DRIFT, f"defects.{e.get('id', '?')}",
                  f"`status: {e.get('status')}` is not open | fixed | dead",
                  "refuted → `dead`; confirmed → `basis: measured` and `open` until "
                  "the fix lands, then `fixed`. Nothing depending on this entry is "
                  "revisited while the word is unknown",
                  "27 dead-dependency cascade")


def check_changes_defect_cascade(facts: dict, f: Findings) -> None:
    """Check 34, the defect half. A `changes[]` entry can rest on a hypothesis as
    well as on a decision: "C11 deferred until D1 is verified". When D1 resolved —
    false — the deferral turned from provisional into permanent, and no rule asked
    anyone to say so. `depends_on: [defects.D1]` plus `reviewed_on:` makes the
    arrow followable: a dependency that settled after the entry was last reviewed
    is DRIFT."""
    for idx, e in enumerate(facts.get("changes") or []):
        if not isinstance(e, dict):
            continue
        cid = str(e.get("id") or e.get("file") or f"[{idx}]")
        reviewed = to_date(e.get("reviewed_on"))
        for dep in e.get("depends_on") or []:
            parsed = parse_ref(dep)
            if parsed and parsed[0] not in ("defects", "alternatives"):
                continue
            key = parsed[1] if parsed else str(dep)
            target = next((x for k in ("defects", "alternatives")
                           for x in facts.get(k) or []
                           if isinstance(x, dict) and str(x.get("id")) == key), None)
            if target is None:
                continue
            st = norm(target.get("status"))
            measured = norm(target.get("basis")) == "measured"
            if not (st in ("dead", "fixed") or measured):
                continue
            when = max((d for _, d in moved_on(target)), default=None)
            if reviewed and (when is None or reviewed >= when):
                continue
            state = f"`status: {st}`" if st in ("dead", "fixed") else "`basis: measured`"
            f.add(DRIFT, f"changes.{cid}",
                  f"depends on `{key}`, now {state}"
                  + (f" ({when})" if when else "")
                  + (f", with `reviewed_on: {reviewed}` before that" if reviewed
                     else ", and was never `reviewed_on:` since"),
                  "the premise has an answer — confirm `kind:` still holds (a "
                  "deferral waiting on it may now be permanent, or due), then set "
                  "`reviewed_on:`",
                  "34 changes[] dependency on a revised decision")


def _defect_ref(raw) -> str:
    """`D1` and `defects.D1` name the same defect."""
    parsed = parse_ref(raw)
    return parsed[1] if parsed and parsed[0] == "defects" else str(raw).strip()


def check_fixes_landed(facts: dict, f: Findings) -> None:
    """Check 47. `changes[].fixes: [D1, ...]` ties a change to the defects it fixes.
    Real case: fourteen defects stayed `open` for rounds after the change fixing
    each had merged, and surfaced only when `ship.py` refused with 23 blockers at
    once. When every change naming a defect carries `built_on:` and the defect is
    still `open` with no `outcome:`, the registry is behind the tree."""
    defects = {str(d.get("id")): d for d in facts.get("defects") or []
               if isinstance(d, dict) and d.get("id") is not None}
    fixers: dict[str, list[dict]] = {}
    for idx, e in enumerate(facts.get("changes") or []):
        if not isinstance(e, dict) or e.get("fixes") is None:
            continue
        cid = str(e.get("id") or e.get("file") or f"[{idx}]")
        fixes = e["fixes"]
        if not isinstance(fixes, list):
            f.add(DRIFT, f"changes.{cid}", "`fixes:` is not a list",
                  "`fixes: [D1, D4]` — the `defects[]` ids this change fixes",
                  "47 fix landed, defect open")
            continue
        for raw in fixes:
            key = _defect_ref(raw)
            if key not in defects:
                f.add(DRIFT, f"changes.{cid}",
                      f"`fixes:` names `{raw}`, which is not a `defects[]` id",
                      "name an existing defect, or drop it from `fixes:`",
                      "47 fix landed, defect open")
                continue
            fixers.setdefault(key, []).append(e)
    for key, entries in fixers.items():
        d = defects[key]
        if norm(d.get("status")) not in ("", "open") or d.get("outcome"):
            continue
        if not all(to_date(e.get("built_on")) for e in entries):
            continue      # a `built_on:` that is not a date is check 39's
        ids = ", ".join(dict.fromkeys(str(e.get("id") or e.get("file") or "?")
                                      for e in entries))
        last = max((to_date(e.get("built_on")) for e in entries
                    if to_date(e.get("built_on"))), default=None)
        f.add(DRIFT, f"defects.{key}",
              f"fix landed ({ids}, built" + (f" {last}" if last else "")
              + ") and the defect is still `open`",
              "flip it to `status: fixed` with an `outcome:` naming the change, or "
              "say in `outcome:` why it stays open — at ship time an open defect "
              "is a blocker",
              "47 fix landed, defect open")


def check_planned_landed(facts: dict, repo_root: Path, status_rank: int,
                         root_is_real: bool, c: Candidates,
                         tree: WorkTree | None = None) -> None:
    """Check 48, candidates. A `kind: planned` entry with no `built_on:` whose file
    has commits since the set was drafted is probably built and unregistered. Real
    case: 19 entries had merged and kept `kind: planned` with no date through the
    whole of `implementing`; they surfaced as 19 DRIFTs only after the flip to
    `shipped`. A commit touching a file is not proof it is built — a busy file is
    touched by unrelated work — so this lists, it does not judge."""
    if status_rank != STATUS_RANK["implementing"] or not root_is_real:
        return
    pending = [(e, raw) for e, raw in change_paths(facts)
               if norm(e.get("kind")) == "planned" and e.get("built_on") is None
               and confined(repo_root, raw) is not None]
    if not pending:
        return
    tracking = facts.get("tracking") if isinstance(facts.get("tracking"), dict) else {}
    ref = tree.sha if isinstance(tree, GitTree) else "HEAD"
    base = str(tracking.get("base_sha") or "").strip()
    if base:
        # The registry is input: only a hex id that resolves to a commit reaches
        # `git log`, never a value git could read as an option (`--output=...`).
        base = (_git(repo_root, "rev-parse", "--verify", "--quiet",
                     f"{base}^{{commit}}")
                if re.fullmatch(r"[0-9a-fA-F]{7,40}", base) else None) or ""
    drafted = to_date((facts.get("dates") or {}).get("drafted")
                      if isinstance(facts.get("dates"), dict) else None)
    if base:
        args, since = [f"{base}..{ref}"], f"`{base[:7]}`"
    elif drafted:
        # a bare date is read with the current time of day: midnight, explicitly
        args, since = [f"--since={drafted.isoformat()}T00:00:00", ref], str(drafted)
    else:
        return        # no lower bound: the whole history would match every file
    # Registry paths are literal (no `:(glob)` / `:!` magic), printed unquoted and
    # relative to the root the set's paths are relative to.
    out = _git(repo_root, "--literal-pathspecs", "-c", "core.quotePath=false", "log",
               "--relative", "--format=", "--name-only", *args, "--",
               *[raw for _, raw in pending])
    if out is None:
        return
    touched = {line.strip() for line in out.splitlines() if line.strip()}
    hits = [f"{e.get('id') or raw} (`{raw}`)" for e, raw in pending
            if any(t == raw or t.startswith(raw + "/") for t in touched)]
    if not hits:
        return
    shown = ", ".join(hits[:8]) + (f", +{len(hits) - 8} more" if len(hits) > 8 else "")
    on = f" on `{tree.label}`" if tree is not None and tree.label else ""
    c.add("48", "changes", f"{len(hits)} `kind: planned` entr"
          f"{'y' if len(hits) == 1 else 'ies'} with no `built_on:` have commits"
          f"{on} since {since}: {shown} — date the ones that landed")


def planned_unbuilt(facts: dict) -> list[str]:
    """`kind: planned` entries with no `built_on:` — what check 39 reports one by one
    once the set is `shipped`."""
    return [str(e.get("id") or raw) for e, raw in change_paths(facts)
            if norm(e.get("kind")) == "planned" and e.get("built_on") is None]


def ship_blockers(facts: dict, today: datetime.date | None) -> list[dict]:
    """The CONTRADICTIONs that would fire the moment `status:` flips to `shipped`.
    `ship.py` refuses on this list, and `audit` prints its length every round of
    an `implementing` set, so the two cannot disagree. Real case: 31 rounds of
    `implementing` with no count, then 23 blockers at once at ship time."""
    preview = dict(facts)
    preview["status"] = "shipped"
    f = Findings()
    check_basis_gates(preview, f, today)
    check_acceptance_state(preview, STATUS_RANK["shipped"], f)
    return [x for x in f.items if x["severity"] == CONTRADICTION]


def ship_readiness(facts: dict, today: datetime.date | None) -> dict | None:
    """`{"blockers": N, "unbuilt": M}` for an `implementing` set, else None. Below
    `implementing` everything is a blocker, so the count says nothing."""
    if norm(facts.get("status")) != "implementing":
        return None
    return {"blockers": len(ship_blockers(facts, today)),
            "unbuilt": len(planned_unbuilt(facts))}


def group_risks(risks: list) -> list[tuple[list[str], str, str, list]]:
    """One accepted decision covering several defects is copied into each — six
    copies in a real set — and printed six times it reads as six decisions. Risks
    with the same expiry, reason and closing criteria print once, ids together."""
    out: list[tuple[list[str], str, str, list]] = []
    index: dict[tuple, int] = {}
    for rid, detail, because, _left, closing in risks:
        key = (detail, because, repr(closing))
        if key in index:
            out[index[key]][0].append(str(rid))
            continue
        index[key] = len(out)
        out.append(([str(rid)], detail, because, closing))
    return out


def format_ship_readiness(ready: dict) -> str:
    line = f"ship-ready: {ready['blockers']} blocker{'s' if ready['blockers'] != 1 else ''}"
    if ready["unbuilt"]:
        line += f" + {ready['unbuilt']} planned without `built_on:`"
    return line + " (`--as-status shipped` lists them)"


LOG_MAX_LINES = 800
# Lines undercount a log written in long paragraphs. Real case: 701 lines, 103KB — about
# 26k tokens, well past what one read holds, and silent under the line threshold alone.
LOG_MAX_BYTES = 80_000
ROTATE_KEEP_ROUNDS = 5
LOG_FILE_RECORD_ANY = re.compile(
    r"`?(?P<file>[\w./-]+\.(?:md|ya?ml|tpl|json))`?(?:\s*\((?P<inner>[^()]*)\))?")


def git_blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _file_records(line: str) -> list[tuple[str, int | None, str | None]]:
    """-> [(file, lines, blob)] named on one `**Read:**` / `**Edits:**` line."""
    out = []
    for m in LOG_FILE_RECORD_ANY.finditer(line):
        inner = m.group("inner") or ""
        lines = re.search(r"(\d+)\s*(?:lines?|líneas?)", inner)
        blob = re.search(r"blob\s+([0-9a-f]{7,40})", inner)
        short = re.fullmatch(r"\s*(\d+)\s*,\s*([0-9a-f]{7,40})\s*", inner)
        if short:           # `(520, c732dbe)` — the same record, abbreviated
            lines, blob = short, re.match(r".*?,\s*([0-9a-f]{7,40})", inner)
        out.append((m.group("file"), int(lines.group(1)) if lines else None,
                    blob.group(1) if blob else None))
    return out


def _collect_entry(entries: list[dict], n: int, line: int, rid: str, body: str) -> None:
    """One record per round: the versions its `Read:` and `Edits:` lines claim.
    A stub and its completion share an id and are merged into one."""
    read = [r for m in re.finditer(r"^\*\*Read:\*\*.*$", body, re.M)
            for r in _file_records(m.group(0))]
    edits = [r for m in re.finditer(r"^\*\*Edits:\*\*.*$", body, re.M)
             for r in _file_records(m.group(0))]
    if entries and entries[-1]["n"] == n:
        entries[-1]["read"] += read
        entries[-1]["edits"] += edits
        return
    entries.append({"n": n, "id": rid, "line": line, "read": read, "edits": edits})


def _version_differs(a: tuple[int | None, str | None],
                     b: tuple[int | None, str | None]) -> bool:
    """Two records disagree when a field BOTH carry differs. A record with neither
    is unknown, and unknown contradicts nothing."""
    (al, ab), (bl, bb) = a, b
    if al is not None and bl is not None and al != bl:
        return True
    if ab and bb and not (ab.startswith(bb) or bb.startswith(ab)):
        return True
    return False


def _fmt_version(nlines: int | None, blob: str | None) -> str:
    parts = []
    if nlines is not None:
        parts.append(f"{nlines} lines")
    if blob:
        parts.append(f"blob {blob[:7]}")
    return ", ".join(parts) or "no version"


def owning_set(target: Path, spec_dir: Path) -> Path | None:
    """The set a file belongs to, when that set is not this one and keeps a log.
    A set is a directory holding `_facts.yml` — the same thing check 44 resolves a
    qualified citation to. Without a `_log.md` the owner accounts for nothing, and
    the citing set's own record stays the only one."""
    d = target.resolve().parent
    if d == spec_dir.resolve():
        return None
    if (d / "_facts.yml").is_file() and (d / "_log.md").is_file():
        return d
    return None


def _record_key(name: str, spec_dir: Path, repo_root: Path) -> str:
    for base in (spec_dir, repo_root):
        target = confined(base, name)
        if target is not None and target.is_file():
            return str(target.resolve())
    return name


def _last_records(text: str, spec_dir: Path,
                  repo_root: Path) -> dict[str, tuple[str, int, str | None, int | None]]:
    recorded: dict[str, tuple[str, int, str | None, int | None]] = {}
    for fm in re.finditer(r"^\*\*(?:Read|Edits):\*\*.*$", text, re.M):
        base = text[:fm.start()].count("\n") + 1
        for m in LOG_FILE_RECORD_ANY.finditer(fm.group(0)):
            raw_name = m.group("file")
            inner = m.group("inner") or ""
            lines = re.search(r"(\d+)\s*(?:lines?|líneas?)", inner)
            blob = re.search(r"blob\s+([0-9a-f]{7,40})", inner)
            short = re.fullmatch(r"\s*(\d+)\s*,\s*([0-9a-f]{7,40})\s*", inner)
            if short:           # `(520, c732dbe)` — the same record, abbreviated
                lines, blob = short, re.match(r".*?,\s*([0-9a-f]{7,40})", inner)
            recorded[_record_key(raw_name, spec_dir, repo_root)] = (
                raw_name, base, blob.group(1) if blob else None,
                int(lines.group(1)) if lines else None)
    return recorded


def check_log_integrity(facts: dict, spec_dir: Path, repo_root: Path,
                        f: Findings) -> None:
    """Check 16, the half that is parsing. Round ids, the three required fields,
    and the versions each entry recorded against the files as they are now.

    Real case for the last one: the command opening a round's stub failed with a
    shell error, the author read the next line of output instead, and worked a
    whole round with nothing on disk. Noticed only at the end, when the closing
    edit found no anchor. A file whose line count or blob no longer matches the
    last entry that recorded it is exactly that round, seen from the next one.

    `_log.md` grows without bound, and the log outranks the context window only
    while it fits in one — past LOG_MAX_LINES or LOG_MAX_BYTES it is rotated, never
    summarized."""
    log = spec_dir / "_log.md"
    if not log.is_file():
        return
    raw = log.read_text(encoding="utf-8")
    text = re.sub(r"<!--.*?-->", lambda m: "\n" * m.group(0).count("\n"), raw,
                  flags=re.S)
    heads = list(re.finditer(r"^## (R(\d+))\b(.*)$", text, re.M))
    last = 0
    incomplete: list[tuple[int, str, list[str]]] = []
    entries: list[dict] = []     # one per round, stub and completion merged
    for i, h in enumerate(heads):
        n = int(h.group(2))
        ln = text[:h.start()].count("\n") + 1
        # A stub and its completion written as two consecutive headings with one
        # id is one round in two passes — the stub rule's own shape, appended
        # rather than edited in place. Its fields are read across both.
        if i and n == last and int(heads[i - 1].group(2)) == n:
            continue
        if n <= last:
            f.add(CONTRADICTION, f"_log.md:{ln}",
                  f"`{h.group(1)}` after R{last} — round ids must increase",
                  "findings are addressed as `R<n>-F<m>`; a repeated or backwards id "
                  "breaks every reference to them",
                  "16 handoff log")
        last = max(last, n)
        parts = [p for p in re.split(r"\s+·\s+", h.group(3).strip(" ·")) if p]
        j = i + 1
        while j < len(heads) and int(heads[j].group(2)) == n:
            j += 1
        body = text[h.end():heads[j].start() if j < len(heads) else len(text)]
        missing = [lbl for lbl, ok in (
            ("agent", len(parts) >= 2),
            ("Read:", re.search(r"^\*\*Read:\*\*", body, re.M)),
            ("Log read through:", re.search(r"^\*\*Log read through:\*\*", body, re.M)),
        ) if not ok]
        _collect_entry(entries, n, ln, h.group(1), body)
        if missing:
            incomplete.append((ln, h.group(1), missing))
    # A log that stopped recording the fields did so for a stretch of rounds, not
    # one. Fifteen identical findings bury the rest of the report; one finding
    # naming the fifteen does not.
    why = ("without them the entry cannot be checked against anything, which is the "
           "only thing it was for. The labels are read literally, one per line: "
           "`## R<n> · <date> · <agent> · <action>`, `**Read:** <file> (<n> lines, "
           "blob <sha7>) · …` (printed by `audit.py <dir> --read-line`), "
           "`**Log read through:** R<n>`")
    if len(incomplete) > 3:
        fields = sorted({m for _, _, ms in incomplete for m in ms})
        f.add(DRIFT, f"_log.md:{incomplete[0][0]}",
              f"{len(incomplete)} entries miss {', '.join(fields)}: "
              + ", ".join(f"`{rid}` ({', '.join(ms)})" for _, rid, ms in incomplete),
              why, "16 handoff log")
    else:
        for ln, rid, missing in incomplete:
            f.add(DRIFT, f"_log.md:{ln}", f"`{rid}` has no {', '.join(missing)}",
                  why, "16 handoff log")

    # A round reads a version the previous round did not leave. `Read:` of entry N
    # against the last version any earlier entry recorded for the same file —
    # `Edits:` of N-1 usually, `Read:` of N-1 when it did not edit. Real case: R9
    # closed with `_facts.yml` at 634 lines, blob 882d1ff; R10 opened with 633 lines,
    # blob 857ce36 — a `tracking.pr` edit made between rounds, with no round. The
    # disk comparison below never saw it: R10's own stub "legitimised" the version.
    # An `Edits:` naming the file with no version leaves it unknown, not wrong.
    # Keyed by the file, not the spelling: one round writes `_facts.yml`, the next
    # `docs/features/<slug>/_facts.yml`, and a comparison by name would skip the
    # round in between — which is how a real set reported R11 against R9.
    known: dict[str, tuple[str, int | None, str | None]] = {}
    for e in entries:
        for name, nlines, blob in e["read"]:
            if Path(name).name == "_log.md":
                continue    # grows by the entry being written; never compared
            target = next((p for p in (confined(spec_dir, name), confined(repo_root, name))
                           if p is not None and p.is_file()), None)
            k = _record_key(name, spec_dir, repo_root)
            prev = known.get(k)
            is_owned = target is not None and owning_set(target, spec_dir) is not None
            if not is_owned and prev and _version_differs(prev[1:], (nlines, blob)):
                f.add(DRIFT, f"_log.md:{e['line']}",
                      f"`{e['id']}` read `{name}` at {_fmt_version(nlines, blob)}; "
                      f"`{prev[0]}` left it at {_fmt_version(prev[1], prev[2])} — "
                      "edited between rounds",
                      "an edit nobody logged sits between the two entries. Append "
                      "the round that made it, or record it in this entry's "
                      "`**Edits:**` with what changed",
                      "16 handoff log")
            known[k] = (e["id"], nlines, blob)
        for name, nlines, blob in e["edits"]:
            known[_record_key(name, spec_dir, repo_root)] = (e["id"], nlines, blob)

    owners: dict[Path, dict[str, tuple[str, int, str | None, int | None]]] = {}

    def get_owner_records(owner: Path) -> dict[str, tuple[str, int, str | None, int | None]]:
        if owner not in owners:
            owner_log = owner / "_log.md"
            records: dict[str, tuple[str, int, str | None, int | None]] = {}
            if owner_log.is_file():
                try:
                    raw_owner = owner_log.read_text(encoding="utf-8")
                    text_owner = re.sub(r"<!--.*?-->", lambda m: "\n" * m.group(0).count("\n"),
                                        raw_owner, flags=re.S)
                    records = _last_records(text_owner, owner, repo_root)
                except (OSError, UnicodeDecodeError):
                    records = {}
            owners[owner] = records
        return owners[owner]

    # Only the fields that claim a version: `**Read:**` and `**Edits:**` lines. A
    # file named in narrative is not a claim about which version was read.
    # Keyed by the resolved path, keeping the original spelling for findings, so
    # the last record across all spellings is what is compared against disk.
    recorded = _last_records(text, spec_dir, repo_root)
    for k, (name, ln, blob, nlines) in sorted(recorded.items()):
        target = next((p for p in (confined(spec_dir, name), confined(repo_root, name))
                       if p is not None and p.is_file()), None)
        if target is None or target.name == "_log.md":
            continue
        if blob is None and nlines is None:
            # Required of the set's own files. A code file named in `Edits:` is a
            # pointer to what changed, and its version is git's business.
            ours = target.resolve().parent == spec_dir.resolve() \
                or target.name == "_profile.yml"
            if not ours:
                continue
            f.add(DRIFT, name,
                  f"last named at _log.md:{ln} with no line count or blob",
                  "record `(<n> lines, blob <sha7>)` for every file read or edited — "
                  "without it the version that round worked against cannot be checked",
                  "16 handoff log")
            continue
        data = target.read_bytes()
        now_lines = data.count(b"\n")
        now_blob = git_blob(data)
        if (nlines is not None and nlines != now_lines) or \
                (blob and not now_blob.startswith(blob)):
            owner = owning_set(target, spec_dir)
            if owner is not None:
                owner_rec = get_owner_records(owner).get(str(target.resolve()))
                if owner_rec is not None:
                    _, o_ln, o_blob, o_nlines = owner_rec
                    owner_matches = (o_nlines is None or o_nlines == now_lines) and \
                        (not o_blob or now_blob.startswith(o_blob)) and \
                        (o_nlines is not None or o_blob is not None)
                    if owner_matches:
                        continue
                try:
                    owner_rel = owner.relative_to(repo_root).as_posix()
                except ValueError:
                    owner_rel = str(owner)
                account = f"last there: {_fmt_version(o_nlines, o_blob)}" if owner_rec else "not named there"
                f.add(DRIFT, name,
                      f"last recorded at _log.md:{ln} as "
                      f"{nlines if nlines is not None else '?'} lines"
                      + (f", blob {blob}" if blob else "")
                      + f"; now {now_lines} lines, blob {now_blob[:7]}; "
                      + f"owned by {owner_rel}, whose _log.md does not account for it either ({account})",
                      f"the owning set edited it without a round — audit {owner_rel} and "
                      "append the round there; this set needs no entry for it",
                      "16 handoff log")
            else:
                f.add(DRIFT, name,
                      f"last recorded at _log.md:{ln} as "
                      f"{nlines if nlines is not None else '?'} lines"
                      + (f", blob {blob}" if blob else "")
                      + f"; now {now_lines} lines, blob {now_blob[:7]}",
                      "someone edited without recording it — or a round's stub never "
                      "reached the disk. Append the entry that accounts for this version",
                      "16 handoff log")

    total, size = raw.count("\n"), len(raw.encode("utf-8"))
    if total > LOG_MAX_LINES or size > LOG_MAX_BYTES:
        f.add(POLISH, "_log.md",
              f"{total} lines, {size // 1000}KB — past what one read can hold",
              "rotate, never summarize: `audit.py <dir> --rotate-plan` prints the "
              "cut, the archive and the commands — references/handoff.md §Rotating the log",
              "16 handoff log")


INDEX_LABEL_KEYS = ("kind", "role", "basis", "status", "outcome")


def _node_lines(key, value, lines: list[str]) -> tuple[int, int]:
    """1-based inclusive line span of one entry, from the key (or list item) to the
    last line its value occupies.

    A block node's end mark sits at the next token — often the indentation of the
    following key, one line past the entry. Only a mark with text before it on its
    line ends ON that line. Trailing blank and comment lines belong to nobody."""
    start = (key or value).start_mark.line + 1
    m = value.end_mark
    end = m.line + (1 if m.line < len(lines) and lines[m.line][:m.column].strip() else 0)
    while end > start and (not lines[end - 1].strip()
                           or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    return start, max(start, end)


def _scalar_fields(node) -> dict[str, str]:
    if not isinstance(node, yaml.MappingNode):
        return {}
    return {k.value: v.value for k, v in node.value
            if isinstance(k, yaml.ScalarNode) and isinstance(v, yaml.ScalarNode)}


def _registry_spans(text: str) -> list[tuple]:
    """(top-level key, (first, last), [((first, last), name, scalar fields), ...]) per
    top-level key. The one place spans are measured, shared by `--index` and `--get`."""
    lines = text.split("\n")
    docs = list(yaml.compose_all(text))
    root = docs[-1] if docs else None      # a vault-ingested registry: the last document
    if not isinstance(root, yaml.MappingNode):
        return []
    out = []
    for key, value in root.value:
        inner = []
        if isinstance(value, yaml.SequenceNode):
            for i, item in enumerate(value.value):
                f = _scalar_fields(item)
                name = f.get("id") or f.get("file") or f"[{i}]"
                inner.append((_node_lines(None, item, lines), name, f))
        elif isinstance(value, yaml.MappingNode) and any(
                isinstance(v, yaml.MappingNode) for _, v in value.value):
            for k, v in value.value:
                inner.append((_node_lines(k, v, lines), k.value, _scalar_fields(v)))
        out.append((key, _node_lines(key, value, lines), inner))
    return out


def get_entries(text: str, keys: list[str]) -> tuple[list[str], list[str]]:
    """The exact registry lines of each KEY (`defects.D2`, `limits.foo`, or a bare
    top-level key), each preceded by `# <key> L<a>-<b>`. Returns (blocks, missing)."""
    lines = text.split("\n")
    spans: dict[str, tuple[int, int]] = {}
    for key, span, inner in _registry_spans(text):
        spans.setdefault(key.value, span)
        for sp, name, _ in inner:
            spans.setdefault(f"{key.value}.{name}", sp)
    blocks, missing = [], []
    for k in keys:
        if k not in spans:
            missing.append(k)
            continue
        a, b = spans[k]
        blocks.append(f"# {k} L{a}-{b}\n" + "\n".join(lines[a - 1:b]))
    return blocks, missing


def registry_index(text: str) -> list[str]:
    """The registry's table of contents: every top-level key, and every entry inside a
    container, with the lines it spans.

    A real registry reached 307KB, and every round read it whole to touch three
    entries. This is what lets a round read the entries it needs by offset instead —
    `Read(offset=start, limit=end-start+1)` — and the whole file only when it means
    to. Spans come from the YAML parser's own marks, not from a regex over the text,
    so a flow-style entry spanning four lines and a block entry spanning forty are
    measured the same way. Comments above an entry belong to no span."""
    out = []
    for key, (a, b), inner in _registry_spans(text):
        count = f" ({len(inner)})" if inner else ""
        out.append(f"L{a}-{b}".ljust(12) + f"{key.value}{count}")
        for (x, y), name, f in inner:
            # Enum values only: `outcome:` is sometimes a paragraph, and an index
            # line that carries one is no longer an index.
            label = " · ".join(str(f[k]) for k in INDEX_LABEL_KEYS
                               if f.get(k) and len(str(f[k])) <= 24 and " " not in str(f[k]))
            out.append("  " + f"L{x}-{y}".ljust(12) + f"{key.value}.{name}"
                       + (f"  {label}" if label else ""))
    return out


_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)(?:(?<=[ \t])#+)?[ \t]*$")
_COMMENT_START_RE = re.compile(r"^ {0,3}<!--")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def doc_sections(text: str) -> list[dict]:
    """Sections of one markdown doc, with 1-based line spans.

    ATX headings only, none inside a fenced block (closing fence: same character,
    at least as long) or an HTML comment. A section runs from its heading to the
    line before the next heading of the same or a higher level, so a parent contains
    its children. `own_end` stops at the first heading of any level — the lines the
    section itself wrote. Non-empty lines before the first heading form a
    `(preamble)` pseudo-section."""
    lines = [l.rstrip("\r") for l in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    heads: list[tuple[int, int, str]] = []          # (line, level, title)
    fence = None                                    # (char, length)
    in_comment = False
    for n, line in enumerate(lines, 1):
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        if fence:
            m = _FENCE_RE.match(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= fence[1] \
                    and not line.strip().strip(fence[0]):
                fence = None
            continue
        m = _FENCE_RE.match(line)
        if m:
            fence = (m.group(1)[0], len(m.group(1)))
            continue
        if _COMMENT_START_RE.match(line):               # HTML block, CommonMark type 2
            if "-->" not in line.partition("<!--")[2]:
                in_comment = True
            continue
        stripped = re.sub(r"<!--.*?-->", "", line)
        h = _HEADING_RE.match(stripped)
        if h:
            heads.append((n, len(h.group(1)), h.group(2).strip()))
    total = len(lines)
    out = []
    first = heads[0][0] if heads else total + 1
    if any(l.strip() for l in lines[:first - 1]):
        out.append({"level": 0, "title": "(preamble)", "start": 1,
                    "end": first - 1, "own_end": first - 1})
    for i, (n, level, title) in enumerate(heads):
        end = total
        for n2, l2, _ in heads[i + 1:]:
            if l2 <= level:
                end = n2 - 1
                break
        own_end = (heads[i + 1][0] - 1) if i + 1 < len(heads) else total
        out.append({"level": level, "title": title, "start": n, "end": end,
                    "own_end": own_end})
    return out


def _registry_keys(facts: dict, text: str) -> tuple[set[str], dict[str, list[str]],
                                                    dict[str, list[str]]]:
    """(entry keys as `--get` names them, {list id: [top.id]}, {list top: [names]})."""
    keys: set[str] = set()
    ids: dict[str, list[str]] = {}
    names: dict[str, list[str]] = {}
    for key, _span, inner in _registry_spans(text):
        top = str(key.value)
        keys.add(top)
        names[top] = []
        for _sp, name, f in inner:
            full = f"{top}.{name}"
            keys.add(full)
            names[top].append(name)
            if f.get("id"):
                ids.setdefault(str(f["id"]), []).append(full)
    return keys, ids, names


def _entry_key(path: str, keys: set[str], names: dict[str, list[str]]) -> str | None:
    """A datum's registry path trimmed to its entry key (`defects[1].claim` ->
    `defects.D2`, `limits.foo.max` -> `limits.foo`, `status` -> `status`)."""
    m = re.match(r"([^.\[]+)(?:\[(\d+)\])?", path)
    if not m:
        return None
    top = m.group(1)
    if top not in keys:
        return None
    if m.group(2) is not None:
        lst = names.get(top) or []
        i = int(m.group(2))
        return f"{top}.{lst[i]}" if i < len(lst) else top
    rest = path[m.end():]
    if rest.startswith("."):
        second = re.match(r"\.([^.\[]+)", rest)
        if second and f"{top}.{second.group(1)}" in keys:
            return f"{top}.{second.group(1)}"
    return top


_NUM_VALUE_RE = re.compile(r"^\d+([.,]\d+)?$")
_SHORT_ID_RE = re.compile(r"^[A-Za-z]\d$")


def _value_cite_ok(value: str, body: str, m: re.Match) -> bool:
    """A purely numeric value cites only with >= 4 digits and standing alone: `100%`
    or the `524` of `1.524` is a number of the prose, not the registry's."""
    if not _NUM_VALUE_RE.match(value):
        return True
    if sum(c.isdigit() for c in value) < 4:
        return False
    # `.`/`,` break the cite only as part of a number (`1.524`, `30,000.5`), not as the
    # sentence's own punctuation: `timeout 30000.` still cites
    b1 = body[m.start() - 1] if m.start() > 0 else ""
    b2 = body[m.start() - 2] if m.start() > 1 else ""
    a1 = body[m.end()] if m.end() < len(body) else ""
    a2 = body[m.end() + 1] if m.end() + 1 < len(body) else ""
    if b1.isdigit() or a1.isdigit() or a1 == "%":
        return False
    if b1 in ".," and b2.isdigit():
        return False
    if a1 in ".," and a2.isdigit():
        return False
    return True


def doc_index(facts: dict, facts_text: str,
              spec_dir: Path) -> tuple[list[dict], list[dict]]:
    """(docs, skipped). Per doc of `docs[]` that exists in the set (any role, never
    `_`-prefixed): its sections with line spans and the registry entries each cites on
    its own lines (`cites`; `maybe` for a short bare id). One pass per doc. `skipped`:
    the `docs[]` files not indexed, with why."""
    keys, ids, names = _registry_keys(facts, facts_text)
    tops = {k for k in keys if "." not in k}
    qual_rx = re.compile(r"(?<![\w.])([A-Za-z_][\w-]*)\.([\w-]+)(?![\w])")
    id_rx = re.compile(r"(?<![\w.])([A-Za-z]+\d+)(?![\w])") if ids else None
    datums = collect_datums(facts)
    docs: list[dict] = []
    skipped: list[dict] = []
    seen: set[Path] = set()
    for entry in facts.get("docs") or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("file") or "")
        if not name or Path(name).name.startswith("_"):
            continue
        path = confined(spec_dir, name)
        if path is None:
            skipped.append({"file": name, "reason": "outside the set"})
            continue
        if not path.exists():
            skipped.append({"file": name, "reason": "missing"})
            continue
        if not path.is_file():
            skipped.append({"file": name, "reason": "not a file"})
            continue
        if path in seen:
            continue
        seen.add(path)
        data = path.read_bytes()
        text = data.decode("utf-8-sig", errors="replace")
        lines = [l.rstrip("\r") for l in text.split("\n")]
        if lines and lines[-1] == "":
            lines.pop()
        present = datums_in(datums, text)
        rx = build_datum_regex(present)
        sections = doc_sections(text)
        for s in sections:
            body = "\n".join(lines[s["start"] - 1:s["own_end"]])
            hits: list[tuple[int, str]] = []
            maybes: list[tuple[int, str]] = []
            for m in qual_rx.finditer(body):
                k = f"{m.group(1)}.{m.group(2)}"
                if m.group(1) in tops and k in keys:
                    hits.append((m.start(), k))
            # a bare id or a value counts only when it names exactly one entry (`top.key`): a date
            # shared by 23 fields, or a value that only resolves to a top-level key (`title`,
            # `dates`), says nothing about which entry the section rests on. An id of one letter
            # and one digit (`D1`, `R2`) is also an ordinary word ("Cloudflare D1 y R2"): `maybe`
            if id_rx:
                for m in id_rx.finditer(body):
                    owners = set(ids.get(m.group(1), []))
                    if len(owners) == 1:
                        (maybes if _SHORT_ID_RE.match(m.group(1)) else hits).append(
                            (m.start(), next(iter(owners))))
            if rx:
                for m in rx.finditer(body):
                    if not _value_cite_ok(m.group(0), body, m):
                        continue
                    owners = {_entry_key(p, keys, names) for p in present.get(m.group(0), [])}
                    owners.discard(None)
                    if len(owners) == 1:
                        k = owners.pop()
                        if "." in k:
                            hits.append((m.start(), k))
            cites: list[str] = []
            for _pos, k in sorted(hits, key=lambda h: h[0]):
                if k not in cites:
                    cites.append(k)
            maybe: list[str] = []
            for _pos, k in sorted(maybes, key=lambda h: h[0]):
                if k not in cites and k not in maybe:
                    maybe.append(k)
            s["cites"] = cites
            s["maybe"] = maybe
        docs.append({"file": name, "lines": data.count(b"\n"), "blob": git_blob(data)[:7],
                     "role": str(entry.get("role") or ""), "sections": sections})
    return docs, skipped


DOC_INDEX_CITE_CAP = 12


def print_doc_index(docs: list[dict], slug: str, skipped: list[dict] | None = None) -> None:
    print(f"# doc-index — {slug}\n")
    for d in docs:
        role = f" role: {d['role']}" if d["role"] in ("legacy", "derived", "tests") else ""
        print(f"## {d['file']} ({d['lines']} lines, blob {d['blob']}){role}")
        for s in d["sections"]:
            indent = "  " * max(s["level"] - 1, 0)
            span = f"L{s['start']}-{s['end']}"
            print(span.ljust(12) + f"{indent}§ {s['title']}")
            if s["cites"]:
                shown = s["cites"][:DOC_INDEX_CITE_CAP]
                more = len(s["cites"]) - len(shown)
                tail = f", +{more} more" if more else ""
                print("    cites: " + ", ".join(shown) + tail)
            if s["maybe"]:
                print("    maybe: " + ", ".join(s["maybe"][:DOC_INDEX_CITE_CAP]))
        print()
    for sk in skipped or []:
        print(f"skipped: {sk['file']} ({sk['reason']})")
    print("Read a section by its span: offset = a, limit = b - a + 1.")


def print_doc_cites(docs: list[dict], keys: list[str],
                    names: dict[str, list[str]] | None = None) -> dict[str, list[dict]]:
    """Per KEY, the sections citing it (own lines: `start`..`own_end`; `end` is the whole
    section). A top-level KEY with entries aggregates the cites of its children."""
    found: dict[str, list[dict]] = {}
    for k in keys:
        members = {k}
        if names and names.get(k):
            members = {f"{k}.{n}" for n in names[k]}
        rows = []
        for d in docs:
            for s in d["sections"]:
                sure = members & set(s["cites"])
                if sure or members & set(s["maybe"]):
                    row = {"file": d["file"], "start": s["start"], "end": s["end"],
                           "own_end": s["own_end"], "title": s["title"]}
                    if not sure:
                        row["maybe"] = True
                    rows.append(row)
        found[k] = rows
    return found


def version_stamp(name: str, data: bytes, what: str | None = None) -> str:
    """`name` (N lines, blob abc1234[ — what]) — measured as check 16 re-measures."""
    if what is not None:
        if any(c in what for c in ("(", ")", "\n", "\r")):
            raise ValueError(f"what cannot contain '(', ')' or newline: {what!r}")
    nlines = data.count(b"\n")
    blob = git_blob(data)[:7]
    desc = f" — {what}" if what else ""
    return f"`{name}` ({nlines} lines, blob {blob}{desc})"


def _resolve_named(names: list[str], spec_dir: Path,
                   repo_root: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    files: list[tuple[str, Path]] = []
    missing: list[str] = []
    for name in names:
        target = next((p for p in (confined(spec_dir, name),
                                   confined(repo_root, name))
                       if p is not None and p.is_file()), None)
        if target is None:
            missing.append(name)
        else:
            files.append((name, target))
    return files, missing


def strip_html_comments(raw: str) -> str:
    """Blank out `<!-- … -->` comments, keeping their newlines so line numbers hold.
    Comments nest: `<!-- a <!-- b --> c -->` is one comment (the template's example
    rounds sit in one that holds another). An opener with no matching closer falls
    back to the first `-->`, as a plain non-greedy match would; none at all stays."""
    out: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        start = raw.find("<!--", i)
        if start < 0:
            out.append(raw[i:])
            break
        out.append(raw[i:start])
        depth, j = 1, start + 4
        while depth:
            o, c = raw.find("<!--", j), raw.find("-->", j)
            if c < 0:
                break
            if 0 <= o < c:
                depth, j = depth + 1, o + 4
            else:
                depth, j = depth - 1, c + 3
        if depth:  # unbalanced: first closer, or the opener is plain text
            c = raw.find("-->", start + 4)
            if c < 0:
                out.append(raw[start:start + 4])
                i = start + 4
                continue
            j = c + 3
        out.append("\n" * raw.count("\n", start, j))
        i = j
    return "".join(out)


def rotate_plan_data(facts: dict, spec_dir: Path,
                     today: datetime.date | None = None, *,
                     allow_existing_archive: bool = False) -> tuple[int, "str | dict"]:
    """The rotation of `_log.md` as data: the cut, archive name and header, the bytes
    that move and the bytes that stay, the stage carry, the sha7 guards.

    -> (0, plan dict) when there is something to rotate; (0, why) when there is not;
    (1, why) on a refusal. `rotate_plan` prints it and scripts/rotate.py executes it,
    so the cut is derived once."""
    log_path = spec_dir / "_log.md"
    if not log_path.is_file():
        return 0, f"nothing to rotate — 0 lines, 0KB, under {LOG_MAX_LINES} lines / {LOG_MAX_BYTES // 1000}KB"

    raw_bytes = log_path.read_bytes()
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return 1, "--rotate-plan: _log.md is not valid UTF-8"

    total_lines = raw.count("\n")
    total_bytes = len(raw_bytes)
    total_kb = round(total_bytes / 1000)

    # 1. Size gate (within both line and byte limits)
    if total_lines <= LOG_MAX_LINES and total_bytes <= LOG_MAX_BYTES:
        return 0, f"nothing to rotate — {total_lines} lines, {total_kb}KB, under {LOG_MAX_LINES} lines / {LOG_MAX_BYTES // 1000}KB"

    # Strip comments while preserving newlines for line counting
    text = strip_html_comments(raw)
    heads = list(re.finditer(r"^## (R(\d+))\b(.*)$", text, re.M))

    if not heads:
        return 0, f"nothing to rotate — {total_lines} lines, {total_kb}KB, under {LOG_MAX_LINES} lines / {LOG_MAX_BYTES // 1000}KB"

    # 2. Refusals
    # - the file does not end in \n
    if not raw.endswith("\n"):
        return 1, "--rotate-plan: _log.md does not end in newline"

    # - the slug contains '
    slug = str(facts.get("feature") or spec_dir.name)
    if "'" in slug:
        return 1, f"--rotate-plan: slug {slug!r} contains single quote"

    class _RoundGroup:
        def __init__(self, num: int, first_head: re.Match, start_line: int):
            self.num = num
            self.first_head = first_head
            self.start_line = start_line
            self.start_pos = first_head.start()
            self.end_pos = len(text)
            self.headings: list[re.Match] = [first_head]

    groups: list[_RoundGroup] = []
    last_n = 0
    for h in heads:
        n = int(h.group(2))
        ln = text[:h.start()].count("\n") + 1
        if groups and n == groups[-1].num:
            groups[-1].headings.append(h)
            continue
        # - the round ids decrease
        if n <= last_n:
            return 1, f"--rotate-plan: round ids decrease in _log.md ({h.group(1)} after R{last_n})"
        last_n = n
        if groups:
            groups[-1].end_pos = h.start()
        groups.append(_RoundGroup(n, h, ln))

    # Size gate: only one round group
    if len(groups) <= 1:
        return 0, f"nothing to rotate — {total_lines} lines, {total_kb}KB, under {LOG_MAX_LINES} lines / {LOG_MAX_BYTES // 1000}KB"

    preamble_lines = groups[0].start_line - 1
    raw_lines_ke = re.findall(r"[^\n]*\n", raw)  # the file ends in \n; same lines as `text`
    preamble_text = "".join(raw_lines_ke[:preamble_lines])
    preamble_bytes = len(preamble_text.encode("utf-8"))

    # Stage transitions
    stage_pattern = re.compile(r"^\*\*Stage:\*\*\s*(\S+)\s*(?:→|->)\s*(\S+)", re.M)
    real_transitions: list[tuple[int, int, str, str, str]] = []  # (group_idx, round_num, from, to, full_line)
    carried_stages: list[tuple[int, int, str, str, str]] = []

    for idx, grp in enumerate(groups):
        grp_text = text[grp.start_pos:grp.end_pos]
        for m in stage_pattern.finditer(grp_text):
            fr = m.group(1).strip("`")
            to = m.group(2).strip("`")
            full_line = grp_text[m.start():grp_text.find("\n", m.start()) if grp_text.find("\n", m.start()) != -1 else len(grp_text)]
            if fr != to:
                real_transitions.append((idx, grp.num, fr, to, full_line))
            else:
                carried_stages.append((idx, grp.num, fr, to, full_line))

    budget_lines = LOG_MAX_LINES // 2
    budget_bytes = LOG_MAX_BYTES // 2

    cut_group_idx = None
    cut_reason = ""

    if real_transitions:
        last_trans_idx, last_trans_round, trans_from, trans_to, _ = real_transitions[-1]
        if last_trans_idx > 0:
            trans_cut_line = groups[last_trans_idx].start_line
            trans_kept_lines = preamble_lines + (total_lines - trans_cut_line + 1)
            trans_kept_bytes = preamble_bytes + len(
                "".join(raw_lines_ke[trans_cut_line - 1:]).encode("utf-8"))
            if trans_kept_lines <= budget_lines and trans_kept_bytes <= budget_bytes:
                cut_group_idx = last_trans_idx
                cut_reason = f"last Stage transition at R{last_trans_round} (kept part fits budget)"
            else:
                if trans_kept_bytes > budget_bytes:
                    why_exceed = f"transition at R{last_trans_round} would keep {round(trans_kept_bytes / 1000)}KB, which is over {budget_bytes // 1000}KB"
                else:
                    why_exceed = f"transition at R{last_trans_round} would keep {trans_kept_lines} lines, which is over {budget_lines} lines"
                fallback_k = min(ROTATE_KEEP_ROUNDS, len(groups) - 1)
                cut_group_idx = len(groups) - fallback_k
                cut_reason = f"last {fallback_k} rounds kept ({why_exceed})"
        else:
            fallback_k = min(ROTATE_KEEP_ROUNDS, len(groups) - 1)
            cut_group_idx = len(groups) - fallback_k
            cut_reason = f"last {fallback_k} rounds kept (transition at R{last_trans_round} is in first round group)"
    else:
        fallback_k = min(ROTATE_KEEP_ROUNDS, len(groups) - 1)
        cut_group_idx = len(groups) - fallback_k
        if carried_stages:
            carried_round = carried_stages[-1][1]
            cut_reason = f"last {fallback_k} rounds kept (no Stage transition in _log.md; R{carried_round}'s is carried)"
        else:
            cut_reason = f"last {fallback_k} rounds kept (no Stage transition in _log.md)"

    cut_group = groups[cut_group_idx]
    cut_line = cut_group.start_line
    arch_start = preamble_lines + 1
    arch_end = cut_line - 1

    first_arch_n = groups[0].num
    last_arch_n = groups[cut_group_idx - 1].num
    archive_name = f"_log-R{first_arch_n}-R{last_arch_n}.md"
    # quoted where it enters the printed commands; the plan is pasted into a shell

    # - the archive name already exists
    archive_exists = (spec_dir / archive_name).exists()
    if archive_exists and not allow_existing_archive:
        return 1, f"--rotate-plan: archive {archive_name} already exists"

    arch_lines_count = arch_end - arch_start + 1
    archived_text = "".join(raw_lines_ke[preamble_lines:cut_line - 1])
    kept_tail_text = "".join(raw_lines_ke[cut_line - 1:])
    arch_bytes = len(archived_text.encode("utf-8"))
    arch_kb = round(arch_bytes / 1000)

    kept_lines_count = preamble_lines + (total_lines - cut_line + 1)
    kept_bytes = preamble_bytes + len(kept_tail_text.encode("utf-8"))
    kept_kb = round(kept_bytes / 1000)

    raw_lines = [ln[:-1] for ln in raw_lines_ke]
    cut_head_line = raw_lines[cut_line - 1]
    m_head = re.match(r"^(## \S+)", cut_head_line)
    head_stub = (m_head.group(1) if m_head else f"## R{cut_group.num}") + " · …"

    last_head_line = raw_lines[groups[-1].start_line - 1]
    rotate_open = bool(re.search(r"·\s*rotate(?:\s+—.*)?\s*$", last_head_line))
    today_str = (today or datetime.date.today()).isoformat()
    next_n = groups[-1].num + 1

    status = norm(facts.get("status")) or "draft"
    carry_content = None
    if status != "draft":
        kept_text = preamble_text + kept_tail_text
        kept_stages = stage_pattern.findall(kept_text)
        if not kept_stages:
            archived_real = [t for t in real_transitions if t[0] < cut_group_idx]
            if archived_real:
                _, real_n, real_from, real_to, _ = archived_real[-1]
                carry_content = (f"**Stage:** {status} → {status} — carried, not a transition; "
                                 f"the last real one (`{real_from} → {real_to}`, R{real_n}) is in {archive_name}")
            else:
                archived_carried = [c for c in carried_stages if c[0] < cut_group_idx]
                if archived_carried:
                    c_line = archived_carried[-1][4]
                    m_prev = re.search(r"the last real one \((`[^`]+`), R(\d+)\) is in (\S+)", c_line)
                    if m_prev:
                        carry_content = (f"**Stage:** {status} → {status} — carried, not a transition; "
                                         f"the last real one ({m_prev.group(1)}, R{m_prev.group(2)}) is in {m_prev.group(3)}")
                    else:
                        carry_content = f"**Stage:** {status} → {status} — carried, not a transition; in {archive_name}"
                else:
                    carry_content = f"**Stage:** {status} → {status} — carried, not a transition; in {archive_name}"

    archive_header = (
        f"# Handoff log — {slug} — archive R{first_arch_n}–R{last_arch_n}\n"
        "\n"
        "Archived rounds from _log.md. Historical record — never edited,\n"
        "never summarized. New rounds continue in _log.md.\n"
        "Read this file when a carried finding points into it.\n"
        "\n"
        "---\n"
        "\n"
    )
    return 0, {
        "slug": slug,
        "raw_bytes": raw_bytes,
        "total_lines": total_lines,
        "total_kb": total_kb,
        "blob7": git_blob(raw_bytes)[:7],
        "cut_line": cut_line,
        "head_stub": head_stub,
        "cut_reason": cut_reason,
        "first_arch_n": first_arch_n,
        "last_arch_n": last_arch_n,
        "archive_name": archive_name,
        "archive_exists": archive_exists,
        "arch_start": arch_start,
        "arch_end": arch_end,
        "arch_kb": arch_kb,
        "preamble_lines": preamble_lines,
        "kept_lines": kept_lines_count,
        "kept_bytes": kept_bytes,
        "kept_kb": kept_kb,
        "rotate_open": rotate_open,
        "last_head_line": last_head_line,
        "next_n": next_n,
        "today": today_str,
        "stage_carry": carry_content,
        "prefix_sha7": git_blob((preamble_text + archived_text).encode("utf-8"))[:7],
        "archive_header": archive_header,
        "archived_text": archived_text,
        "kept_text": preamble_text + kept_tail_text,
    }


def rotate_plan(facts: dict, spec_dir: Path,
                today: datetime.date | None = None) -> tuple[int, str]:
    """Print the cut, archive name, stage carry and exact shell commands to rotate
    `_log.md` without summarizing or losing a byte. Exits without auditing. The plan
    itself is `rotate_plan_data`; scripts/rotate.py runs it instead of printing it."""
    code, plan = rotate_plan_data(facts, spec_dir, today=today)
    if not isinstance(plan, dict):
        return code, plan
    P = plan
    archive_name = P["archive_name"]
    archive_q = shlex.quote(archive_name)  # quoted where it enters the commands; the plan is pasted into a shell
    cut_line, arch_end, preamble_lines = P["cut_line"], P["arch_end"], P["preamble_lines"]
    first_n, last_n = P["first_arch_n"], P["last_arch_n"]
    total_lines = P["total_lines"]

    if preamble_lines > 0:
        keep_span = f"lines 1–{preamble_lines} + {cut_line}–{total_lines}"
    else:
        keep_span = f"lines {cut_line}–{total_lines}"
    keep_str = f"keep:    {keep_span} — {P['kept_lines']} lines, {P['kept_kb']}KB"
    if P["rotate_open"]:
        round_str = f"round:   rotate round already open: `{P['last_head_line'].strip()}`"
    else:
        round_str = f"round:   open the stub first: `## R{P['next_n']} · {P['today']} · <agent> · rotate`"

    before_str = "before:  `audit.py <dir> --open` — its open findings are the `Carried open:` index"
    after_str = f"after:   `audit.py <dir> --read-line {archive_name}` → the record for `Archived:` and `Edits:`; then the audit"

    header_lines = [
        f"# rotate plan — _log.md ({total_lines} lines, {P['total_kb']}KB, blob {P['blob7']})",
        f"cut:     line {cut_line}, before `{P['head_stub']}` — {P['cut_reason']}",
        f"archive: {archive_name} — R{first_n}–R{last_n}, lines {P['arch_start']}–{arch_end}, {P['arch_kb']}KB",
        keep_str,
        round_str,
    ]
    if P["stage_carry"]:
        header_lines.append(f"stage:   carry `{P['stage_carry']}` in the rotate entry")
    header_lines.append(before_str)

    prefix_sha7 = P["prefix_sha7"]
    slug = P["slug"]
    arch_start = P["arch_start"]
    fixed_header_lines = (
        "'Archived rounds from _log.md. Historical record — never edited,' "
        "'never summarized. New rounds continue in _log.md.' "
        "'Read this file when a carried finding points into it.'"
    )

    if preamble_lines > 0:
        cmd_printf_sed = f"{{ printf '%s\\n' '# Handoff log — {slug} — archive R{first_n}–R{last_n}' '' {fixed_header_lines} '' '---' ''; sed -n '{arch_start},{arch_end}p' _log.md; }} > {archive_q} && \\"
        cmd_kept = f"{{ sed -n '1,{preamble_lines}p' _log.md; sed -n '{cut_line},$p' _log.md; }} > _log.md.kept && \\"
        cmd_cmp = f"{{ sed -n '1,{preamble_lines}p' _log.md.kept; sed '1,8d' {archive_q}; sed '1,{preamble_lines}d' _log.md.kept; }} | cmp - _log.md && \\"
    else:
        cmd_printf_sed = f"{{ printf '%s\\n' '# Handoff log — {slug} — archive R{first_n}–R{last_n}' '' {fixed_header_lines} '' '---' ''; sed -n '1,{arch_end}p' _log.md; }} > {archive_q} && \\"
        cmd_kept = f"{{ sed -n '{cut_line},$p' _log.md; }} > _log.md.kept && \\"
        cmd_cmp = f"{{ sed '1,8d' {archive_q}; cat _log.md.kept; }} | cmp - _log.md && \\"

    sh_commands = [
        "```sh",
        f"cd {shlex.quote(str(spec_dir))} && \\",
        f"test \"$(head -n {arch_end} _log.md | git hash-object --stdin | cut -c1-7)\" = {prefix_sha7} && \\",
        cmd_printf_sed,
        cmd_kept,
        cmd_cmp,
        "mv _log.md.kept _log.md && echo rotated",
        "```",
    ]

    output = "\n".join(header_lines) + "\n" + "\n".join(sh_commands) + "\n" + after_str
    return 0, output


def read_line(facts: dict, spec_dir: Path, repo_root: Path,
              names: list[str]) -> tuple[str, list[str]]:
    """-> (the `**Read:**` line, names that resolve to no file).

    An entry's `Read:` is the one field that proves which version was reviewed, and
    writing it by hand is a `wc -l` and a `git hash-object` per file, every round,
    typed into one line. This prints that line with the arithmetic check 16 will
    redo against it — same line count, same blob — so the two cannot disagree on
    how a file is measured.

    With no names it covers the set: the registry, every `docs[]` file on disk, the
    profile. That is what is there to read, not what was read; the line claims the
    second, so the caller keeps the files it opened. `_log.md` is left out — check
    16 never compares it, and `Log read through:` is the field that speaks for it."""
    files: list[tuple[str, Path]] = []
    missing: list[str] = []
    if names:
        files, missing = _resolve_named(names, spec_dir, repo_root)
    else:
        files.append(("_facts.yml", spec_dir / "_facts.yml"))
        for entry in facts.get("docs") or []:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("file", ""))
            target = confined(spec_dir, name)
            if target is not None and target.is_file():
                files.append((name, target))
        prof = facts.get("profile")
        target = profile_path(str(prof), spec_dir, repo_root) if prof else None
        if target is not None:
            # Named the way check 16 will resolve it: against the spec dir, else
            # against the repo root. `../_profile.yml` resolves against neither.
            for base in (spec_dir.resolve(), repo_root.resolve()):
                if base in target.parents:
                    files.append((target.relative_to(base).as_posix(), target))
                    break
            else:
                files.append((str(prof), target))
    parts = []
    for name, target in files:
        data = target.read_bytes()
        parts.append(version_stamp(name, data))
    return "**Read:** " + " · ".join(parts), missing


def edits_line(spec_dir: Path, repo_root: Path,
               items: list[str]) -> tuple[str, list[str]]:
    """-> (the `**Edits:**` line, names that resolve to no file).

    Each ITEM is either `FILE` or `FILE=WHAT`. If the whole argument resolves to a
    file, it is taken as a file with no description; otherwise it is split at the
    first `=` into a filename and a description.
    """
    resolved: list[tuple[str, Path, str | None]] = []
    missing: list[str] = []
    for item in items:
        found, _ = _resolve_named([item], spec_dir, repo_root)
        if found:
            resolved.append((item, found[0][1], None))
            continue
        if "=" in item:
            name, what = item.split("=", 1)
            found, _ = _resolve_named([name], spec_dir, repo_root)
            if found:
                resolved.append((name, found[0][1], what))
                continue
            missing.append(name)
        else:
            missing.append(item)

    if missing:
        return "", missing

    parts = []
    for name, target, what in resolved:
        data = target.read_bytes()
        parts.append(version_stamp(name, data, what))
    return "**Edits:** " + " · ".join(parts), []


def _truncate_finding_line(line: str, maxlen: int = 160) -> str:
    s = line.strip()
    return s[:maxlen - 1] + "…" if len(s) > maxlen else s


IN_LINE_CAP = 3


def open_items(facts: dict, spec_dir: Path, repo_root: Path,
               today: datetime.date | None = None,
               as_json: bool = False, compact: bool = False,
               facts_text: str | None = None, preview: bool = False) -> None:
    """Print only what still demands action in a spec set, exiting without auditing.

    In a long-running spec set with tens of log entries, reading _log.md and the
    entire facts registry just to find what is open burns thousands of tokens.
    This derives the open state mechanically: findings without dispositions, open
    defects (with days left on accepted risks), acceptance criteria not yet
    signed, deferred changes, and runnable commands."""
    today = today or datetime.date.today()

    # 1. status and tracking
    status = str(facts.get("status") or "draft")
    tracking = facts.get("tracking") if isinstance(facts.get("tracking"), dict) else {}
    tracking_branch = tracking.get("branch")
    tracking_shipped_in = tracking.get("shipped_in")

    # 2. findings without a disposition (from _log.md)
    log_path = spec_dir / "_log.md"
    open_findings = []
    deferred_findings = []
    if log_path.is_file():
        raw_log = log_path.read_text(encoding="utf-8")
        clean_log = re.sub(r"<!--.*?-->", lambda m: "\n" * m.group(0).count("\n"),
                           raw_log, flags=re.S)
        head_matches = list(re.finditer(r"^##\s+(R(\d+))\b(.*)$", clean_log, re.M))
        rounds_by_id: dict[int, dict] = {}
        for i, h in enumerate(head_matches):
            rn = int(h.group(2))
            start = h.end()
            end = head_matches[i + 1].start() if i + 1 < len(head_matches) else len(clean_log)
            body = clean_log[start:end]
            if rn not in rounds_by_id:
                rounds_by_id[rn] = {
                    "id": h.group(1),
                    "n": rn,
                    "bodies": [body],
                    "headers": [h.group(0)],
                }
            else:
                rounds_by_id[rn]["bodies"].append(body)
                rounds_by_id[rn]["headers"].append(h.group(0))

        sorted_rounds = [rounds_by_id[k] for k in sorted(rounds_by_id.keys())]

        finding_line_re = re.compile(r"^\s*-\s+(R\d+-F\d+)\b\s*(.*)$")
        disp_re = re.compile(
            r"(?:→|->)\s*(?:\*\*)?(confirmed|rejected|deferred|superseded)\b(?P<after>.*)$",
            re.I
        )
        id_re = re.compile(r"\b(R\d+-F\d+(?:-dead)?)\b")

        findings: dict[str, dict] = {}
        carried_open: set[str] = set()

        for r in sorted_rounds:
            rn = r["n"]
            rid = r["id"]
            is_rotate = any("· rotate" in h or " rotate" in h for h in r["headers"])
            for body in r["bodies"]:
                lines = body.splitlines()
                in_findings = False
                in_carried = False
                for line in lines:
                    if re.match(r"^\s*\*\*Findings:\*\*", line):
                        in_findings = True
                        continue
                    if in_findings:
                        if re.match(r"^\s*\*\*[^*]+:\*\*", line):
                            in_findings = False
                        else:
                            m = finding_line_re.match(line)
                            if m:
                                fid = m.group(1)
                                text_line = _truncate_finding_line(line)
                                if fid not in findings:
                                    findings[fid] = {
                                        "id": fid,
                                        "round_id": rid,
                                        "round_n": rn,
                                        "line": text_line,
                                    }

                    if is_rotate:
                        if re.match(r"^\s*\*\*Carried open:\*\*", line):
                            in_carried = True
                            after = re.sub(r"^\s*\*\*Carried open:\*\*\s*", "", line).strip()
                            for fid in re.findall(r"\b(R\d+-F\d+)\b", after):
                                carried_open.add(fid)
                            continue
                        if in_carried:
                            if re.match(r"^\s*\*\*[^*]+:\*\*", line):
                                in_carried = False
                            else:
                                for fid in re.findall(r"\b(R\d+-F\d+)\b", line):
                                    carried_open.add(fid)

        dispositions: dict[str, dict] = {}
        for r in sorted_rounds:
            rn = r["n"]
            for body in r["bodies"]:
                for line in body.splitlines():
                    m = disp_re.search(line)
                    if m:
                        before = line[:m.start()]
                        target_ids = id_re.findall(before)
                        disp_status = m.group(1).lower()
                        after = m.group("after")
                        if "**" in after:
                            inside_bold, _, rest_after = after.partition("**")
                            waiting_on = (inside_bold + rest_after).strip()
                        else:
                            waiting_on = after.strip()
                        waiting_on = re.sub(r"^(?:[:.]|\s*—|\s*-)\s*", "", waiting_on).strip()

                        for target_id in target_ids:
                            if target_id.endswith("-dead"):
                                target_id = target_id[:-5]
                            if target_id in findings and rn >= findings[target_id]["round_n"]:
                                dispositions[target_id] = {
                                    "status": disp_status,
                                    "round_n": rn,
                                    "waiting_on": waiting_on,
                                }
                    dead_matches = re.findall(r"\b(R\d+-F\d+)-dead\b", line)
                    for dead_id in dead_matches:
                        if dead_id in findings and rn >= findings[dead_id]["round_n"]:
                            if dead_id not in dispositions:
                                dispositions[dead_id] = {
                                    "status": "rejected",
                                    "round_n": rn,
                                    "waiting_on": "",
                                }

        for fid, f_info in findings.items():
            if fid in carried_open:
                open_findings.append(f_info)
                continue
            if fid not in dispositions:
                open_findings.append(f_info)
            elif dispositions[fid]["status"] == "deferred":
                deferred_findings.append({
                    "id": f_info["id"],
                    "round_id": f_info["round_id"],
                    "round_n": f_info["round_n"],
                    "line": f_info["line"],
                    "waiting_on": dispositions[fid]["waiting_on"],
                })

    # 3. defects open
    open_defects = []
    for d in facts.get("defects") or []:
        if not isinstance(d, dict):
            continue
        if norm(d.get("status")) == "open":
            d_id = str(d.get("id", "?"))
            basis = norm(d.get("basis")) or "asserted"
            acc = d.get("accepted")
            has_acc = isinstance(acc, dict)
            until = None
            days_left = None
            if has_acc:
                raw_until = acc.get("until")
                if isinstance(raw_until, datetime.date):
                    until = raw_until
                elif raw_until:
                    try:
                        until = datetime.date.fromisoformat(str(raw_until).strip())
                    except ValueError:
                        until = None
                if until:
                    days_left = (until - today).days
            open_defects.append({
                "id": d_id,
                "basis": basis,
                "accepted": has_acc,
                "until": until.isoformat() if until else None,
                "days_left": days_left,
            })

    # 4. accepted risks due within EXPIRY_WARNING_DAYS
    due_risks_raw = due_accepted_risks(facts, today)
    due_risks = [
        {"id": r[0], "detail": r[1], "because": r[2], "days_left": r[3],
         "closing_criteria": r[4]}
        for r in due_risks_raw
    ]

    # 5. acceptance criteria not signed
    acc_items = normalize_acceptance(facts)
    unsigned_acceptance = [
        {"id": e["id"], "item": e["item"], "status": e["status"],
         "verified_on": e.get("verified_on"),
         "closes": (str(e["closes"]).strip() if e.get("closes") else None),
         "attempts_count": len(e.get("attempts") or [])
         if isinstance(e.get("attempts"), list) else 0}
        for e in acc_items
        if e["status"] not in ("approved", "retired")
    ]

    # 6. changes deferred
    deferred_changes = []
    for c in facts.get("changes") or []:
        if not isinstance(c, dict):
            continue
        if norm(c.get("kind")) == "deferred":
            deferred_changes.append({
                "id": str(c.get("id", "?")),
                "file": str(c.get("file", "")),
                "change": str(c.get("change", "")).strip(),
                "reopens_when": str(c.get("reopens_when", "")).strip(),
            })

    # 6b. where each registry entry above is discussed: the sections `--doc-index` finds
    # citing it, from one doc_index() pass (the same cites as `--doc-index --cites`)
    entry_keys: list[str] = []
    for prefix, group in (("defects", open_defects), ("defects", due_risks),
                          ("acceptance", unsigned_acceptance),
                          ("changes", deferred_changes)):
        for e in group:
            k = f"{prefix}.{e['id']}"
            if k not in entry_keys:
                entry_keys.append(k)
    sections_of: dict[str, list[dict]] = {}
    if entry_keys:
        if facts_text is None:
            ftxt_path = spec_dir / "_facts.yml"
            facts_text = ftxt_path.read_text(encoding="utf-8") if ftxt_path.is_file() else ""
        docs_idx, _skipped = doc_index(facts, facts_text, spec_dir)
        sections_of = print_doc_cites(docs_idx, entry_keys)

    def sections_for(prefix: str, entry_id: str) -> list[dict]:
        return sections_of.get(f"{prefix}.{entry_id}", [])

    def in_line(rows: list[dict]) -> str:
        if not rows:
            return "      in: not cited in any doc"
        # spans only, grouped by file: titles are long (a real set's line grew --open from 32
        # to 49 KB); `--doc-index` or `--doc-index --cites KEY` gives the headings
        by_file: dict[str, list[str]] = {}
        rows = sorted(rows, key=lambda r: bool(r.get("maybe")))  # sure cites first
        for r in rows[:IN_LINE_CAP]:
            by_file.setdefault(r["file"], []).append(
                f"L{r['start']}-{r['own_end']}" + (" (maybe)" if r.get("maybe") else ""))
        more = len(rows) - min(len(rows), IN_LINE_CAP)
        return ("      in: " + "; ".join(f"{f} {', '.join(spans)}" for f, spans in by_file.items())
                + (f" (+{more} more)" if more else ""))

    def sec_count(rows: list[dict]) -> str:
        if not rows:
            return " · not cited"
        maybe = sum(1 for r in rows if r.get("maybe"))
        sure = len(rows) - maybe
        return (f" · {sure} section{'s' if sure != 1 else ''}"
                + (f" + {maybe} maybe" if maybe else ""))

    def emit(line: str, prefix: str, entry_id: str) -> None:
        rows = sections_for(prefix, entry_id)
        if compact:
            # the 80 covers the whole line: id, status and suffix, not only the item text
            suffix = sec_count(rows)
            if len(line) + len(suffix) > 80:
                line = line[:max(80 - len(suffix) - 1, 20)].rstrip() + "…"
            print(line + suffix)
        else:
            print(line)
            print(in_line(rows))

    for prefix, group in (("defects", open_defects), ("defects", due_risks),
                          ("acceptance", unsigned_acceptance),
                          ("changes", deferred_changes)):
        for e in group:
            e["sections"] = [{k: r.get(k, False) if k == "maybe" else r[k]
                              for k in ("file", "start", "own_end", "end", "title", "maybe")}
                             for r in sections_for(prefix, e["id"])]

    # 7. where the scripts are
    prof_rel = facts.get("profile")
    prof_file = profile_path(str(prof_rel), spec_dir, repo_root) if prof_rel else None
    prof_display = str(prof_file) if prof_file else (str(prof_rel) if prof_rel else None)
    command_keys = []
    if prof_file and prof_file.is_file():
        try:
            prof_data = yaml.safe_load(prof_file.read_text(encoding="utf-8")) or {}
            cmds = prof_data.get("commands")
            if isinstance(cmds, dict):
                command_keys = sorted([k for k, v in cmds.items() if v is not None])
        except Exception:
            pass

    if as_json:
        data = {
            "status": status,
            "tracking": {
                "branch": tracking_branch,
                "shipped_in": tracking_shipped_in,
            },
            "findings_open": open_findings,
            "findings_deferred": deferred_findings,
            "defects_open": open_defects,
            "accepted_risks_due": due_risks,
            "acceptance_unsigned": unsigned_acceptance,
            "changes_deferred": deferred_changes,
            "ship_ready": None if preview else ship_readiness(facts, today),
            "scripts": {
                "profile": prof_display,
                "commands": command_keys,
            },
        }
        print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
        return

    # Text output. Whole by default (the handoff brief reads it); `compact` cuts
    # each item's free text at 80 characters.
    def clip(text: str, reserve: int = 0) -> str:
        """`reserve`: width of the suffix printed after the text, so text + suffix
        stays within the 80."""
        text = str(text)
        limit = max(80 - reserve, 20)
        return text if not compact or len(text) <= limit else text[:limit - 1].rstrip() + "…"

    def room(prefix: str, entry_id: str) -> int:
        return len(sec_count(sections_for(prefix, entry_id))) if compact else 0

    parts = [f"status: {status}"]
    if tracking_branch:
        parts.append(f"tracking.branch: {tracking_branch}")
    if tracking_shipped_in:
        parts.append(f"shipped_in: {tracking_shipped_in}")
    ready = None if preview else ship_readiness(facts, today)
    if ready is not None:
        parts.append(format_ship_readiness(ready))
    print(" · ".join(parts))
    print()

    print("## Findings without a disposition")
    if open_findings:
        for f_item in open_findings:
            print(f"  {clip(f_item['line'])}")
    else:
        print("  none")
    if deferred_findings:
        print("\n  deferred, waiting on:")
        for f_item in deferred_findings:
            waiting = f": {clip(f_item['waiting_on'])}" if f_item["waiting_on"] else ""
            print(f"  - {f_item['id']}{waiting}")
    print()

    print("## Defects open")
    if open_defects:
        for d in open_defects:
            line = f"  defects.{d['id']} — basis: {d['basis']}"
            if d["accepted"]:
                days_str = f", {d['days_left']} days left" if d["days_left"] is not None else ""
                line += f" · accepted until: {d['until']}{days_str}"
            emit(line, "defects", d["id"])
    else:
        print("  none")
    print()

    print(f"## Accepted risks due within {EXPIRY_WARNING_DAYS} days")
    if due_risks:
        for r in sorted(due_risks, key=lambda x: x["days_left"] if x["days_left"] is not None else 999):
            days = r["days_left"]
            when = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"
            rows = sections_for("defects", r["id"])
            head = f"  defects.{r['id']} — expires {when} ({clip(r['detail'], room('defects', r['id']) + 1)})"
            if compact:
                suffix = sec_count(rows)
                if len(head) + len(suffix) > 80:
                    head = head[:max(80 - len(suffix) - 1, 20)].rstrip() + "…"
                print(head + suffix)
            else:
                print(head)
            for c in r.get("closing_criteria") or []:
                print(f"      {format_closing_criterion(c)}")
            if not compact:
                print(in_line(rows))
    else:
        print("  none")
    print()

    print("## Acceptance criteria not signed")
    if unsigned_acceptance:
        for a in unsigned_acceptance:
            v_on = f" · verified_on: {a['verified_on']}" if a.get("verified_on") else ""
            closes = f" · closes {a['closes']}" if a.get("closes") else ""
            n = a.get("attempts_count") or 0
            tries = f" · {n} attempt{'s' if n != 1 else ''}" if n else ""
            emit(f"  acceptance.{a['id']} — status: {a['status']}{v_on}{closes}{tries} · {clip(a['item'], room('acceptance', a['id']))}",
                 "acceptance", a["id"])
    else:
        print("  none")
    print()

    print("## Changes deferred")
    if deferred_changes:
        for c in deferred_changes:
            emit(f"  changes.{c['id']} ({c['file']}) — reopens when: {clip(c['reopens_when'], room('changes', c['id']))}",
                 "changes", c["id"])
    else:
        print("  none")
    print()

    print("## Where the scripts are")
    print(f"  profile: {prof_display or 'none'}")
    if command_keys:
        print(f"  commands: {', '.join(command_keys)}")
    else:
        print("  commands: none")


def format_closing_criterion(crit: dict) -> str:
    """One line for a criterion that `closes:` an accepted risk: its attempt count and
    last attempt. Shared by `report()` and `--open`, so the two cannot say different
    things about the same criterion — the real case was `--open` printing `D1 —
    expires in 11 days` with nothing under it while the audit printed AC23's attempt."""
    cid = crit["id"]
    cnt = crit["attempts_count"]
    att_word = "attempt" if cnt == 1 else "attempts"
    last = crit.get("last_attempt")
    if not last:
        return f"{cid}: 0 attempts"
    d = last.get("date")
    outc = last.get("outcome")
    bec = last.get("aborted_because")
    bec_suffix = f" — {bec}" if bec else ""
    return f"{cid}: {cnt} {att_word}, last {d} {outc}{bec_suffix}"


MATRIX_VALUE_WIDTH = 60


def correspondence(facts: dict, prose: dict[str, str], in_scope: list[dict]) -> dict:
    """The correspondence matrix: each registry datum x each doc, counted.

    The protocol's output opens with this table and an agent used to build it by
    hand — one grep per datum per doc, then the table typed out. Every cell of it
    is a string search, and `render.py` already ran that search to draw the same
    table in the view. It is printed here from that one implementation.

    A count is a verbatim citation. What it cannot say is why a cell is empty: the
    doc has no reason to cite the datum, or cites it in other words — and the
    second is check 1, which stays a person's. Only rows cited somewhere are kept;
    a datum no doc writes out is a note or a claim far more often than an orphan,
    and ids never named in prose are check 21's."""
    ids = {d["file"]: d["id"] for d in in_scope}
    labels = [ids.get(name, "?") for name in prose]
    if "?" in labels or len(set(labels)) != len(labels):
        # Two docs under one column would have their counts merged into it.
        labels = [Path(name).stem for name in prose]
    docs = [{"id": label, "file": name, "text": text}
            for label, (name, text) in zip(labels, prose.items())]
    datums, per_doc, _ = trace_datums(facts, docs)
    rows = []
    for value, paths in datums.items():
        counts = [per_doc[d["id"]].get(value, 0) for d in docs]
        if any(counts):
            rows.append({"value": value, "paths": paths, "counts": counts})
    return {"docs": labels, "rows": rows, "uncited": len(datums) - len(rows)}


def print_matrix(matrix: dict) -> None:
    rows, docs = matrix["rows"], matrix["docs"]
    total = len(rows) + matrix["uncited"]
    print("## Correspondence matrix\n")
    if not rows:
        print(f"None of the registry's {total} datum(s) is cited verbatim in any "
              "doc — check 1 has the whole set to read.\n")
        return
    print("Computed — do not rebuild it by hand. A number is how many times the "
          "datum's exact string occurs in that doc's prose; fenced blocks are not "
          "counted, and a short value (`100`, `2026`) also matches where it means "
          "something else. `·` is what check 1 still has to settle: the doc has no "
          "reason to cite the datum, or cites it in other words.\n")
    print("| datum | registry | " + " | ".join(docs) + " |")
    print("|---|---|" + "---|" * len(docs))
    for row in rows:
        value = " ".join(row["value"].split())
        if len(value) > MATRIX_VALUE_WIDTH:
            value = value[:MATRIX_VALUE_WIDTH - 1] + "…"
        paths = ", ".join(row["paths"][:2])
        if len(row["paths"]) > 2:
            paths += f" +{len(row['paths']) - 2}"
        cells = " | ".join(str(n) if n else "·" for n in row["counts"])
        print(f"| {value.replace('|', chr(92) + '|')} | {paths} | {cells} |")
    print(f"\n{len(rows)} of {total} datums cited verbatim in at least one doc. The "
          f"other {matrix['uncited']} occur in none as written — `view` lists them.\n")


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------

# Every `[human]` and `[script + human]` check the script cannot settle, with the
# doc that has to exist for the comparison to be possible at all. A check missing
# from this list is not "passed" — it is skipped, silently, which is the single
# failure this script exists to prevent. Adding a check here is not optional.
#
# gate: None → always listed. "02" / "02|03" → listed only once that doc is on
# disk, because before it exists there is nothing to compare the registry against
# and telling a human to compare is telling them to do impossible work.
HUMAN_PASS = [
    ("1", "data-vs-registry wording", "every shared datum's exact wording in each doc "
     "— normalization (quoting, escaped pipes) makes this a judgment call", None),
    ("1b", "re-run `evidence.cmd`", "deliberately NOT automated: this script does not "
     "execute commands out of a registry. Re-run them yourself and diff against "
     "`evidence.value`", None),
    ("2", "singletons unique", "`dates.*`, revision tags, `tests_baseline`, version "
     "numbers must read identically in every doc that mentions them — any variance "
     "is a CONTRADICTION", None),
    ("3", "contract shape", "the candidates below are key-set diffs against "
     "`contracts.*`, which is arithmetic. The exception is not: a field the sender "
     "injects downstream is legitimate IF a doc note explains it, and the script "
     "cannot read the note. Find it, or write the POLISH", None),
    ("3.5", "`decisions.*` cited_in", "when a decision changes, walk its `cited_in:` "
     "sections by hand — `sync` replaces values and a premise has no value to replace",
     None),
    ("4", "cross-refs resolve", "mechanical sweeps over-report here; the protocol "
     "lists two exempt shapes and only the first — a section number quoted AS TEXT "
     "— is stripped below. The second, a changelog clause naming a doc once and "
     "then enumerating what changed inside it, cannot be. Verify each hit by eye",
     None),
    ("5", "checklist coverage", "each doc 01 checklist item has a counterpart in doc "
     "02 (implementation/test) and/or doc 03 (stakeholder)", "02|03"),
    ("6", "acceptance parity", "the Definition of Done (doc 02e, or the doc that holds "
     "it) vs `acceptance[]`, criteria with `status: retired` left out", "02"),
    ("7", "scope parity", "`changes[]` vs each doc's affected-components table. "
     "`related_docs[]` do NOT participate — one appearing in a \"what changes\" table "
     "is itself a CONTRADICTION", None),
    ("8", "prose-orphan contracts & endpoints", "the candidates below are ```json / "
     "```http fences and URL shapes in prose with no `contracts.*` / `endpoints.*` "
     "home. Each needs the paragraph around it: a fence can legitimately show a "
     "fragment or a third party's payload this set only reads, and a URL can be a "
     "provider's documented callback that belongs in nobody's registry", None),
    ("9", "sibling docs under other names", "the script globs `*<slug>*` and every "
     "`.md` in the spec dir; a file on this feature's theme whose NAME shares nothing "
     "with the slug is invisible to that and is the half left here", None),
    ("11", "ambiguous counters", "an integer whose meaning depends on a predicate "
     "(`attended`, `resolved`, `remaining`) needs a `note:` or a field name stating "
     "it; two counters that differ with neither is DRIFT", None),
    ("12", "staleness by age", "`evidence.date` (legacy `verified.date`) older than "
     "the last commit touching what it measures, or older than 7 days on a volatile "
     "metric. Check 1b re-runs the command; this one flags the ones you would never "
     "think to re-run because nothing looks wrong", None),
    ("13", "doc 02 executability", "the candidates below are the three regex-able "
     "sub-bullets. The other five are yours and none is mechanizable: a symbol named "
     "but never defined, an edit with no anchor, a B.1 row worded as parity or "
     "negation with no `Falla si:` mutation, a persisted store with no schema, and a "
     "step that needs judgment", "02"),
    ("15", "profile coverage, the halves that are not string comparison",
     "`gap_sweep_layers:` empty while this stack has a shipped layer; "
     "`commands.tests_expect` not contained in `tests_baseline.evidence.value`; a "
     "command pasted into a doc that differs from the profile's with `{}` "
     "substituted; an `references/intake.md` never-guess field the repo cannot "
     "corroborate; `profile:` pointing somewhere the upward walk does not resolve "
     "today. The script settles `repo:` and `app:` and nothing else", None),
    ("16", "handoff log integrity", "only once `_log.md` exists. The script settles "
     "the `Stage:` line, round-id order, the three required fields, the size, and "
     "each file's `wc -l` + blob against the last entry that recorded them; a person "
     "still checks that no finding is carried two rounds with no disposition and "
     "that a `rejected` disposition cites output", None),
    ("42", "prose older than what it cites", "the candidates below are docs whose "
     "`regenerated_on:` predates a change to an entry they cite — built, measured, "
     "revised, retired. `sync` moves values; a sentence that stopped being true has "
     "no value to move. Most citations of a moved entry are still right; read each "
     "listed one against the entry as it is now, then bump `regenerated_on:`", None),
    ("49", "decisions the tests doc never names", "the candidates below are "
     "decisions dated after the tests doc's `regenerated_on:` that it never names. "
     "Write the test or E2E step each one needs and bump `regenerated_on:`; a "
     "decision that needs no test says so once with `untested_because:`", None),
    ("43", "contract vs the code that validates it", "the candidates below are "
     "`contracts.*` fields the `validated_in:` file never names. A validator that "
     "loops over a list defined elsewhere names none and is still right — the "
     "durable answer is a contract parity test in the repo "
     "(references/implementable.md §Contract parity)", None),
    ("46", "doc 02 code blocks vs the tree", "the candidates below are fenced blocks "
     "of doc 02 that name exactly one repo file and no longer appear in it (as a "
     "contiguous run, or at all for under 60% of their lines). Decide which side is "
     "stale: the doc (update the block from the code) or the code (the doc is right "
     "and the fix never landed). A block that shows the pre-change state on purpose "
     "is marked `antes:` / `before:` and is not listed", "02"),
    ("48", "planned entries already landed", "the candidate below lists `kind: "
     "planned` entries with no `built_on:` whose file has commits since the set was "
     "drafted (or since `tracking.base_sha:`). A file touched by unrelated work is "
     "not built; date the ones that landed with the day they did, leave the rest", None),
    ("28", "`tracking.issues` / `pr` / `milestone` on GitHub", "deliberately NOT "
     "automated: an auditor that makes network calls is a different kind of tool. "
     "`gh issue view` / `gh pr view` and check the state matches `status:`", None),
    ("36", "citations of a corrected entry", "the candidates below cite an entry "
     "carrying `corrected_on:` with no mention of the correction nearby. A corrected "
     "entry is usually fixed in place, so a sentence written AFTER the fix is right "
     "as it stands; one written before it may rest on exactly what was corrected. "
     "Nothing in the text says which — read it against `correction:`. Citations of "
     "a RETRACTED entry are findings, not candidates", None),
]


_GROUP_TOKEN = re.compile(
    r"(?P<file>`[^`\s]+\.(?:md|ya?ml|py|json)`)|(?P<date>\b\d{4}-\d{2}-\d{2}\b)"
    r"|(?P<tick>`[^`\n]+`)|(?P<r>\bR\d+\b)"
    r"|(?P<sha>\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b)|(?P<n>(?<![\w<.-])\d+(?![\w>]))")
GROUP_MIN = 3
GROUP_WRAP = 100


def _abstract(text: str) -> tuple[str, list[str]]:
    """Message with its round ids, files, hashes and numbers replaced by
    placeholders, and those values in order — template + values rebuild the text."""
    vals: list[str] = []

    def rep(m: re.Match) -> str:
        vals.append(m.group(0))
        return ("<file>" if m.group("file") else "<date>" if m.group("date")
                else "<v>" if m.group("tick") else "R#" if m.group("r")
                else "<sha>" if m.group("sha") else "<n>")
    return _GROUP_TOKEN.sub(rep, text), vals


def group_findings(items: list[dict]) -> list[list[dict]]:
    """Findings of the same severity, check and message template, in report order.
    A group sits where its first member sat. Lossless: every member is kept, and
    only groups of GROUP_MIN or more are worth a header."""
    keyed: dict[tuple, list[dict]] = {}
    order: list[tuple | int] = []
    for i, x in enumerate(items):
        k = (x["severity"], x["check"], _abstract(x["what"])[0], _abstract(x["fix"])[0])
        if k not in keyed:
            keyed[k] = []
            order.append(k)
        keyed[k].append(x)
    out: list[list[dict]] = []
    for k in order:
        members = keyed[k]
        if len(members) >= GROUP_MIN:
            out.append(members)
        else:
            out.extend([m] for m in members)
    return out


def print_grouped(group: list[dict]) -> None:
    first = group[0]
    all_vals = [_abstract(m["what"])[1] + _abstract(m["fix"])[1] for m in group]
    width = min(len(v) for v in all_vals)
    varying = [i for i in range(width) if len({v[i] for v in all_vals}) > 1]

    def header(text: str, offset: int) -> str:
        """Placeholders only where members differ; a value every member shares is
        printed as it is (`(<n> lines, blob <sha7>)` stays an instruction)."""
        i = [offset]

        def rep(m: re.Match) -> str:
            k = i[0]
            i[0] += 1
            return _abstract(m.group(0))[0] if k in varying or k >= width else m.group(0)
        return _GROUP_TOKEN.sub(rep, text)
    n_what = len(_abstract(first["what"])[1])
    what_t, fix_t = header(first["what"], 0), header(first["fix"], n_what)
    wheres = {m["where"] for m in group}
    where = first["where"] if len(wheres) == 1 else "(various)"
    print(f"{where}: {first['severity']} \u00d7{len(group)}: {what_t}. {fix_t}.")
    # each member shows only the values that differ across the group: the ones every
    # member shares are already in the header, and repeating them hid the ones that matter
    labels = []
    for m, vals in zip(group, all_vals):
        shown = [vals[i] for i in varying] + vals[width:]
        labels.append(" ".join([m["where"]] + shown))
    line = "    "
    for lab in labels:
        piece = lab if line.strip() == "" else " \u00b7 " + lab
        if line.strip() and len(line) + len(piece) > GROUP_WRAP:
            print(line)
            line, piece = "    ", lab
        line += piece
    if line.strip():
        print(line)
    print(f"    \u2514 check {first['check']}")


def report(f: Findings, cands: Candidates, facts: dict, in_scope, deferred,
           prose, as_json: bool, declared_status: str | None = None,
           audited_as: str | None = None,
           today: datetime.date | None = None,
           matrix: dict | None = None,
           tree: tuple[str, str] | None = None,
           baseline: dict | None = None,
           full: bool = False,
           ready: dict | None = None) -> int:
    sort_findings(f)
    for x in f.items:
        if "fingerprint" not in x:
            x["fingerprint"] = finding_fingerprint(x)
    if baseline is None:
        for x in f.items:
            x.pop("baseline", None)

    if baseline is not None:
        has_failing_new = any(
            not x.get("baseline", False) and x["severity"] in (CONTRADICTION, DRIFT)
            for x in f.items
        )
        exit_code = 1 if has_failing_new else 0
    else:
        exit_code = 1 if f.count(CONTRADICTION) else 0

    if as_json:
        accepted_risks_json = []
        for r in live_accepted_risks(facts, today):
            entry = {"id": r[0], "detail": r[1], "days_left": r[3]}
            if r[4]:
                entry["closing_criteria"] = r[4]
            accepted_risks_json.append(entry)
        print(json.dumps({"status": declared_status or facts.get("status"),
                          "audited_as": audited_as, "findings": f.items,
                          "accepted_risks": accepted_risks_json,
                          "candidates": cands.by_check,
                          "matrix": matrix,
                          "tree": ({"checkout": tree[0], "spec": tree[1]} if tree
                                   else None),
                          "deferred_docs": [d["file"] for d in deferred],
                          "ship_ready": ready,
                          "baseline": baseline},
                         indent=2, ensure_ascii=False))
        return exit_code

    status = str(facts.get("status") or "draft")
    shown = (f"status: {declared_status}, audited AS `{audited_as}` — preview, the "
             "file was not touched" if audited_as else f"status: {status}")
    print(f"# audit — {facts.get('feature', '?')}  ({shown})\n")
    scoped = ", ".join(d["file"] for d in in_scope if d["exists"]) or "none"
    print(f"docs in scope: {scoped}")
    if tree:
        print(f"checkout: {tree[0]} · spec branch: {tree[1]} — checks 18, 20, 38, 39 "
              "and 43 read paths from the spec branch")
    if deferred:
        print("not due yet: " + ", ".join(
            f"{d['file']} (stage {d['stage']})" for d in deferred))
    print()

    new_items = [x for x in f.items if not x.get("baseline", False)] if baseline is not None else f.items
    base_items = [x for x in f.items if x.get("baseline", False)] if baseline is not None else []

    if new_items:
        print("## Findings\n")
        for grp in ([[x] for x in new_items] if full else group_findings(new_items)):
            if len(grp) > 1:
                print_grouped(grp)
                continue
            x = grp[0]
            print(f"{x['where']}: {x['severity']}: {x['what']}. {x['fix']}.")
            print(f"    └ check {x['check']}")
        print()

    if baseline is not None:
        print(f"## Baseline findings ({len(base_items)}, from {baseline['file']})\n")
        for x in base_items:
            print(_truncate_finding_line(f"{x['where']}: {x['severity']}: {x['what']}"))
        if baseline["gone"] > 0:
            print(f"{baseline['gone']} baseline finding(s) no longer reported — rewrite with --write-baseline to lock the gain in")
        print()

    have = {d["id"] for d in in_scope if d["exists"]}

    # Check 5, inverted: before docs 02/03 exist there is nothing to cover them
    # WITH, so the items are listed as the input `implement` has to satisfy.
    if not have & {"02", "03"}:
        items = []
        for doc, text in prose.items():
            items += re.findall(r"^\s*[-*]\s*\[[ x]\]\s*(.+)$", text, re.M)
        if items:
            print("## Pending downstream coverage (check 5)\n")
            print("Doc 01 checklist items with no counterpart yet — this is the input "
                  "`implement` must cover, not a finding:\n")
            for i in items:
                print(f"  - {i.strip()}")
            print()

    risks = live_accepted_risks(facts, today)
    due = due_accepted_risks(facts, today)
    if risks:
        print("## Accepted risks, with their expiry\n")
        print("Recorded decisions to ship with a cause still asserted. Not findings "
              "— until the date passes, and then G1 refuses again:\n")
        for rids, detail, because, closing_crits in group_risks(risks):
            print(f"  {', '.join('defects.' + r for r in rids)} — {detail}")
            if because:
                print(f"      {because}")
            for c in closing_crits:
                print(f"      {format_closing_criterion(c)}")
        print()
    if due:
        # Apart from the list above on purpose: the ones that are about to turn
        # back into CONTRADICTIONs are the ones somebody has to act on this week.
        print(f"## Accepted risks due within {EXPIRY_WARNING_DAYS} days\n")
        print("Still not findings. Each becomes a G1 CONTRADICTION the day after "
              "its `until:` — schedule the measurement, or extend `until:` with a "
              "reason a person signs:\n")
        for rid, detail, _, left, closing_crits in sorted(due, key=lambda r: r[3]):
            when = ("today" if left == 0 else "tomorrow" if left == 1
                    else f"in {left} days")
            print(f"  defects.{rid} — expires {when} ({detail})")
            for c in closing_crits:
                print(f"      {format_closing_criterion(c)}")
        print()


    print("## Requires a human pass\n")
    emitted = set()
    by_hand = []
    for num, name, why, gate in HUMAN_PASS:
        if gate and not have & set(gate.split("|")):
            continue
        if not full and not cands.by_check.get(num):
            by_hand.append((num, name))
            continue
        print(f"  check {num:<3} {name} — {why}")
        for cand in cands.by_check.get(num, ()):
            emitted.add(num)
            print(f"      · {cand['where']}: {cand['what']}")
    # A candidate group whose check is gated off, or absent from HUMAN_PASS
    # altogether, would otherwise be computed and silently dropped — the exact
    # failure mode HUMAN_PASS exists to close, one level down.
    for num, items in sorted(cands.by_check.items()):
        if num in emitted or not items:
            continue
        print(f"  check {num:<3} candidates (check not listed above)")
        for cand in items:
            print(f"      · {cand['where']}: {cand['what']}")
    for num, name in by_hand:
        print(f"  check {num:<3} {name}")
    if by_hand:
        print("  (no candidates for these; each still needs a person — "
              "see references/audit-protocol.md)")
    print()

    if matrix:
        print_matrix(matrix)

    c, d, p = f.count(CONTRADICTION), f.count(DRIFT), f.count(POLISH)
    verdict = (f"{c} contradictions, {d} drift, {p} polish" if f.items
               else "clean — every mechanized check passed")
    if baseline is not None:
        verdict += f" · {baseline['new']} new / {baseline['baseline']} baseline"
        if baseline["gone"] > 0:
            verdict += f", {baseline['gone']} gone"
    if deferred:
        verdict += f" · stage {status}: {len(deferred)} doc(s) not due yet"
    if risks:
        verdict += f" · {len(risks)} accepted risk(s) with a due date"
    if due:
        verdict += f", {len(due)} due within {EXPIRY_WARNING_DAYS} days"
    if ready is not None:
        verdict += " · " + format_ship_readiness(ready)
    if cands.total():
        # Counted apart from the findings on purpose. A candidate has no severity
        # yet, so folding it into the verdict would make the count assert something
        # nobody has judged — but leaving it out entirely reads as "nothing to look
        # at", which is the other half of the same lie.
        verdict += (f" · {cands.total()} candidate(s) for the human pass, in "
                    f"{len(cands.by_check)} check(s)")
    print(verdict)
    return exit_code


def run_mechanized_checks(
    facts: dict,
    spec_dir: Path,
    repo_root: Path,
    root_is_real: bool,
    today: datetime.date | None = None,
    declared_status: str | None = None,
    as_status: str | None = None,
) -> tuple[Findings, Candidates, list[dict], list[dict], dict[str, str], object, str | None]:
    """Run every mechanized check on one loaded registry. Shared by full audit
    and `--preflight` so the two can never drift."""
    rank, in_scope, deferred = resolve_stage(facts, spec_dir)
    prose = {d["file"]: d["path"].read_text(encoding="utf-8")
             for d in in_scope if d["exists"]}
    if not prose:
        for path in sorted(spec_dir.glob("[0-9][0-9]*.md")):
            prose[path.name] = path.read_text(encoding="utf-8")

    f, c = Findings(), Candidates()
    check_top_level_keys(facts, f)
    check_docs_on_disk(in_scope, deferred, f)
    check_sibling_docs(facts, spec_dir, repo_root, f)
    check_basis_gates(facts, f, today)
    check_declared_dependencies(facts, f)
    check_changes_vocabulary(facts, f)
    check_acceptance_state(facts, rank, f)
    check_dead_dependency_cascade(facts, f)
    check_changes_decision_cascade(facts, f)
    check_changes_defect_cascade(facts, f)
    check_fixes_landed(facts, f)
    check_defect_status_vocabulary(facts, f)
    check_unique_ids(facts, f)
    tree, checkout = spec_tree(facts, spec_dir, repo_root, root_is_real)
    check_source_coverage(facts, repo_root, rank, f, tree)
    check_built_state(facts, repo_root, rank, f, tree)
    check_planned_landed(facts, repo_root, rank, root_is_real, c, tree)
    check_revision_order(facts, prose, f)
    check_provisional_markers(facts, prose, f)
    check_contract_code(facts, repo_root, f, c, tree)
    check_file_existence(facts, repo_root, rank, f, tree)
    check_anchors(facts, prose, repo_root, f, tree)
    check_orphan_and_dangling_ids(facts, prose, f)
    check_phase_numbering(prose, f)
    check_evidence_cmd_runnable(facts, f)
    check_placeholders(facts, f)
    check_tracking(facts, repo_root, f)
    check_provider_behavior(facts, f)
    check_sample_size(facts, prose, spec_dir, repo_root, f)
    check_run_conditions(facts, spec_dir, repo_root, f)
    check_aborted_runs(facts, f)
    check_absence_of_signal(facts, f)
    check_derived_evidence(facts, spec_dir, repo_root, f)
    check_corrections(facts, prose, spec_dir, repo_root, f, c)
    check_cross_set_value_parity(facts, prose, spec_dir, repo_root, f)
    check_history_in_registry(facts, f)
    check_doc_size(in_scope, f)
    check_profile_and_log(facts, spec_dir, repo_root, root_is_real, f)
    if not as_status or norm(as_status) == norm(declared_status or facts.get("status") or "draft"):
        # Under --as-status the transition has not happened, so the log cannot
        # record it yet; reporting that would be the one finding the preview itself
        # manufactures.
        check_log_stage(facts, spec_dir, f)
    check_log_integrity(facts, spec_dir, repo_root, f)
    check_prose_orphans(facts, prose, c)
    check_contract_shape(facts, prose, c)
    check_cross_refs(facts, prose, in_scope, c)
    check_doc02_executability(facts, prose, in_scope, c)
    check_doc_freshness(facts, prose, rank, c)
    check_tests_doc_decisions(facts, prose, c)
    check_doc02_code_drift(facts, prose, in_scope, rank, repo_root, c, tree)
    return f, c, in_scope, deferred, prose, tree, checkout


def run_preflight(
    spec_dirs: list[str],
    repo_root_arg: str | None = None,
    today: datetime.date | None = None,
    require_shipped: bool = False,
    as_json: bool = False,
) -> int:
    """Concise multi-spec gate check for PR/release closeout and work-pull hooks.
    Fails (exit 1) on any CONTRADICTION, expired accepted risk, or (when
    `require_shipped`) non-shipped status. Exits 2 if any spec cannot be loaded."""
    results = []
    had_load_error = False
    had_failure = False

    for raw_dir in spec_dirs:
        spec_dir = Path(raw_dir).resolve()
        facts_path = spec_dir / "_facts.yml"
        if not facts_path.is_file():
            had_load_error = True
            results.append({
                "spec_dir": str(spec_dir),
                "feature": spec_dir.name,
                "status": None,
                "ok": False,
                "error": f"no _facts.yml in {spec_dir} — not a feature-spec set.",
            })
            continue
        try:
            facts = load_facts(facts_path)
        except yaml.YAMLError as exc:
            had_load_error = True
            results.append({
                "spec_dir": str(spec_dir),
                "feature": spec_dir.name,
                "status": None,
                "ok": False,
                "error": yaml_error_report(facts_path, exc),
            })
            continue

        repo_root, root_is_real = repo_root_for(spec_dir, repo_root_arg)
        status = str(facts.get("status") or "draft")
        feature = str(facts.get("feature") or spec_dir.name)
        f, _c, _in_scope, _deferred, _prose, _tree, _checkout = run_mechanized_checks(
            facts, spec_dir, repo_root, root_is_real, today=today,
            declared_status=status,
        )
        sort_findings(f)
        contradictions = [x for x in f.items if x["severity"] == CONTRADICTION]
        drift_n = f.count(DRIFT)
        polish_n = f.count(POLISH)
        expired = expired_accepted_risks(facts, today)
        ready = ship_readiness(facts, today)
        if ready is None and norm(status) != "shipped" and require_shipped:
            ready = {
                "blockers": len(ship_blockers(facts, today)),
                "unbuilt": len(planned_unbuilt(facts)),
            }

        reasons: list[str] = []
        if contradictions:
            reasons.append(f"{len(contradictions)} contradiction(s)")
        if expired:
            reasons.append(f"{len(expired)} expired accepted risk(s)")
        if require_shipped and norm(status) != "shipped":
            reasons.append(f"not shipped (status={status})")

        ok = not reasons
        if not ok:
            had_failure = True

        results.append({
            "spec_dir": str(spec_dir),
            "feature": feature,
            "status": status,
            "ok": ok,
            "contradictions": len(contradictions),
            "drift": drift_n,
            "polish": polish_n,
            "expired_risks": expired,
            "ship_ready": ready,
            "reasons": reasons,
            "contradiction_items": contradictions,
        })

    passed_n = sum(1 for r in results if r["ok"])
    failed_n = len(results) - passed_n

    if as_json:
        print(json.dumps({
            "preflight": True,
            "require_shipped": require_shipped,
            "passed": passed_n,
            "failed": failed_n,
            "specs": results,
        }, indent=2, ensure_ascii=False))
    else:
        for r in results:
            if r.get("error"):
                print(f"ERROR {r['feature']} — {r['error']}")
                continue
            tag = "PASS" if r["ok"] else "FAIL"
            parts = [
                f"status={r['status']}",
                f"{r['contradictions']} contradictions",
            ]
            if r["expired_risks"]:
                exp_ids = ", ".join(
                    f"{e['id']} {e['days_overdue']}d" if e["days_overdue"] is not None else e["id"]
                    for e in r["expired_risks"]
                )
                parts.append(f"{len(r['expired_risks'])} expired ({exp_ids})")
            else:
                parts.append("0 expired")
            if r["ship_ready"] is not None:
                sr = r["ship_ready"]
                sr_str = f"{sr['blockers']} ship-blocker{'s' if sr['blockers'] != 1 else ''}"
                if sr["unbuilt"]:
                    sr_str += f" (+{sr['unbuilt']} unbuilt)"
                parts.append(sr_str)
            parts.append(f"{r['drift']} drift")
            print(f"{tag:<5} {r['feature']}  " + " · ".join(parts))
            if not r["ok"]:
                for x in r["contradiction_items"]:
                    print(f"  - {x['where']}: {x['what']} [check {x['check']}]")
                for e in r["expired_risks"]:
                    print(f"  - expired accepted risk: defects.{e['id']} — {e['detail']}")
                if require_shipped and norm(r["status"]) != "shipped":
                    print(f"  - not shipped (status={r['status']})")
        print(f"\npreflight: {passed_n}/{len(results)} passed, {failed_n} failed")

    if had_load_error:
        return 2
    return 1 if had_failure else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec_dir", nargs="+",
                    help="spec directory (multiple allowed with --preflight)")
    ap.add_argument("--preflight", action="store_true",
                    help="concise gate check across one or more spec dirs "
                         "(contradictions, expired accepted risks, ship-readiness)")
    ap.add_argument("--require-shipped", action="store_true",
                    help="with --preflight: fail any spec whose status is not `shipped`")
    ap.add_argument("--repo-root", default=None,
                    help="anchor/file resolution root (default: git toplevel)")
    ap.add_argument("--json", action="store_true")
    bg = ap.add_mutually_exclusive_group()
    bg.add_argument("--baseline", default=None, metavar="FILE",
                    help="filter findings against a baseline JSON file, reporting only new ones")
    bg.add_argument("--write-baseline", default=None, metavar="FILE",
                    help="write current findings to a baseline JSON file and exit 0")
    ap.add_argument("--as-status", choices=sorted(STATUS_RANK, key=STATUS_RANK.get),
                    default=None,
                    help="audit the set as if `status:` already read STAGE — in "
                         "memory, the file is not touched")
    ap.add_argument("--today", default=None, metavar="YYYY-MM-DD",
                    help="the date `accepted.until:` is measured against "
                         "(default: the real today)")
    ap.add_argument("--no-matrix", action="store_true",
                    help="leave the correspondence matrix out — for a re-run after "
                         "a fix, when the table was already read")
    ap.add_argument("--index", action="store_true",
                    help="print the registry's table of contents — each top-level "
                         "key and each entry with its line span — and exit without "
                         "auditing")
    ap.add_argument("--doc-index", action="store_true",
                    help="print each doc's sections with line spans and the registry "
                         "entries each cites, and exit without auditing")
    ap.add_argument("--cites", nargs="+", default=None, metavar="KEY",
                    help="with --doc-index: list the sections citing each registry "
                         "KEY instead of the index")
    ap.add_argument("--open", action="store_true",
                    help="print only what still demands action in the set — open "
                         "findings, open defects, unsigned criteria, deferred "
                         "changes, runnable scripts — and exit without auditing")
    ap.add_argument("--compact", action="store_true",
                    help="with --open: one line per item, free text cut at 80 "
                         "characters (default is whole)")
    ap.add_argument("--full", action="store_true",
                    help="in the audit report: print every human-pass check with its "
                         "full description, not only the name of those without "
                         "candidates, and every finding on its own line (no "
                         "grouping of findings sharing a check and message)")
    ap.add_argument("--get", nargs="+", default=None, metavar="KEY",
                    help="print the exact _facts.yml text of each KEY (defects.D2, "
                         "limits.foo, acceptance.AC1, or a top-level key), each "
                         "preceded by `# KEY L<a>-<b>`, and exit without auditing")
    ap.add_argument("--read-line", nargs="*", default=None, metavar="FILE",
                    help="print the `**Read:**` line of a `_log.md` entry — line "
                         "count and blob of each FILE, or of every file of the set "
                         "when none is named — and exit without auditing")
    ap.add_argument("--edits-line", nargs="+", default=None, metavar="FILE[=WHAT]",
                    help="print the `**Edits:**` line of a `_log.md` entry — line "
                         "count and blob of each FILE, with optional description "
                         "after '=', and exit without auditing")
    ap.add_argument("--entry", nargs="?", const="", default=None, metavar="[R<n>]",
                    help="print a stub heading `## R<n>` for a `_log.md` entry "
                         "together with --read-line and/or --edits-line")
    ap.add_argument("--agent", default=None,
                    help="agent identity for --entry heading")
    ap.add_argument("--mode",
                    choices=["author", "review", "implement", "validate", "verify", "sync"],
                    default=None,
                    help="mode/action for --entry heading")
    ap.add_argument("--next-tag", action="store_true",
                    help="print the next revision tag (`v<n>` after the highest in "
                         "`dates.revisions`) and exit without auditing")
    ap.add_argument("--rotate-plan", action="store_true",
                    help="print the cut, archive name, stage carry and exact shell "
                         "commands to rotate _log.md, and exit without auditing")
    args = ap.parse_args(argv)
    if args.require_shipped and not args.preflight:
        ap.error("--require-shipped requires --preflight")
    if len(args.spec_dir) > 1 and not args.preflight:
        ap.error("multiple spec_dir arguments require --preflight")
    if args.preflight:
        for flag, on in (("--open", args.open), ("--index", args.index),
                         ("--doc-index", args.doc_index), ("--get", args.get is not None),
                         ("--read-line", args.read_line is not None),
                         ("--edits-line", args.edits_line is not None),
                         ("--entry", args.entry is not None),
                         ("--next-tag", args.next_tag),
                         ("--rotate-plan", args.rotate_plan),
                         ("--baseline/--write-baseline",
                          bool(args.baseline or args.write_baseline)),
                         ("--as-status", bool(args.as_status)),
                         ("--full", args.full),
                         ("--no-matrix", args.no_matrix)):
            if on:
                ap.error(f"--preflight cannot be used with {flag}")
    if args.compact and not args.open:
        ap.error("--compact only has effect with --open")
    if args.cites is not None and not args.doc_index:
        ap.error("--cites requires --doc-index")
    if args.doc_index:
        for flag, on in (("--index", args.index), ("--get", args.get is not None),
                         ("--open", args.open), ("--rotate-plan", args.rotate_plan),
                         ("--entry", args.entry is not None),
                         ("--read-line", args.read_line is not None),
                         ("--edits-line", args.edits_line is not None),
                         ("--baseline/--write-baseline",
                          bool(args.baseline or args.write_baseline))):
            if on:
                ap.error(f"--doc-index cannot be used with {flag}")
    if args.baseline or args.write_baseline:
        if args.open:
            ap.error("--baseline/--write-baseline cannot be used with --open")
        if args.index:
            ap.error("--baseline/--write-baseline cannot be used with --index")
        if args.read_line is not None:
            ap.error("--baseline/--write-baseline cannot be used with --read-line")
        if args.edits_line is not None:
            ap.error("--baseline/--write-baseline cannot be used with --edits-line")
        if args.entry is not None:
            ap.error("--baseline/--write-baseline cannot be used with --entry")
        if args.rotate_plan:
            ap.error("--baseline/--write-baseline cannot be used with --rotate-plan")
    if args.rotate_plan:
        if args.baseline or args.write_baseline:
            ap.error("--rotate-plan cannot be used with --baseline/--write-baseline")
        if args.open:
            ap.error("--rotate-plan cannot be used with --open")
        if args.index:
            ap.error("--rotate-plan cannot be used with --index")
        if args.read_line is not None:
            ap.error("--rotate-plan cannot be used with --read-line")
        if args.edits_line is not None:
            ap.error("--rotate-plan cannot be used with --edits-line")
        if args.entry is not None:
            ap.error("--rotate-plan cannot be used with --entry")
    if args.write_baseline and args.as_status:
        ap.error("--write-baseline cannot be used with --as-status")
    if args.entry is not None:
        if not args.agent:
            ap.error("--agent is required with --entry")
        if not args.mode:
            ap.error("--mode is required with --entry")
        if args.read_line is None and args.edits_line is None:
            ap.error("--entry requires --read-line and/or --edits-line")
    elif args.agent is not None or args.mode is not None:
        ap.error("--agent and --mode require --entry")
    today = None
    if args.today:
        try:
            today = datetime.date.fromisoformat(args.today)
        except ValueError:
            ap.error(f"--today {args.today!r} is not a YYYY-MM-DD date")

    if args.preflight:
        return run_preflight(
            args.spec_dir,
            repo_root_arg=args.repo_root,
            today=today,
            require_shipped=args.require_shipped,
            as_json=args.json,
        )

    spec_dir = Path(args.spec_dir[0]).resolve()
    facts_path = spec_dir / "_facts.yml"
    if not facts_path.is_file():
        sys.exit(f"no _facts.yml in {spec_dir} — not a feature-spec set.")
    loaded_baseline = None
    if args.baseline:
        loaded_baseline = load_baseline(args.baseline)
        if isinstance(loaded_baseline, str):
            print(loaded_baseline, file=sys.stderr)
            return 2
    try:
        facts = load_facts(facts_path)
    except yaml.YAMLError as exc:
        # Its own exit code: 1 means "audited, contradictions found", and a file
        # that could not be read was not audited.
        print(yaml_error_report(facts_path, exc), file=sys.stderr)
        return 2
    declared_status = str(facts.get("status") or "draft")
    if args.as_status:
        # A shallow copy, never a write: the point is to see what a flip would
        # surface BEFORE making it, in place, so every anchor still resolves against
        # the real tree. Real case: a research set about to go `shipped` was audited
        # on a copy made outside the repo to preview the flip, and 54 findings came
        # back — most of them anchors "missing" only because the copy was elsewhere.
        facts = dict(facts)
        facts["status"] = args.as_status
    repo_root, root_is_real = repo_root_for(spec_dir, args.repo_root)

    if args.open:
        open_items(facts, spec_dir, repo_root, today=today, as_json=args.json,
                   compact=args.compact,
                   facts_text=facts_path.read_text(encoding="utf-8"),
                   preview=bool(args.as_status)
                   and norm(args.as_status) != norm(declared_status))
        return 0

    if args.doc_index:
        ftext = facts_path.read_text(encoding="utf-8")
        docs, skipped = doc_index(facts, ftext, spec_dir)
        if args.cites is not None:
            known, _ids, top_names = _registry_keys(facts, ftext)
            bad = [k for k in args.cites if k not in known]
            if bad:
                print("--cites: no such registry key: " + ", ".join(bad)
                      + " (see --index)", file=sys.stderr)
                return 2
            scalars = [k for k in args.cites if "." not in k and not top_names.get(k)]
            if scalars:
                print("--cites: not an entry: " + ", ".join(scalars)
                      + " (a top-level key without entries; see --index)", file=sys.stderr)
                return 2
            found = print_doc_cites(docs, args.cites, top_names)
            if args.json:
                print(json.dumps({"cites": found, "skipped": skipped},
                                 ensure_ascii=False, indent=2))
            else:
                for k, rows in found.items():
                    print(k)
                    if not rows:
                        print("  not cited in any doc")
                    for r in rows:
                        line = f"  {r['file']} L{r['start']}-{r['own_end']} § {r['title']}"
                        if r["own_end"] < r["end"]:
                            line += f" (section L{r['start']}-{r['end']})"
                        if r.get("maybe"):
                            line += " (maybe)"
                        print(line)
                for sk in skipped:
                    print(f"skipped: {sk['file']} ({sk['reason']})")
            return 0
        if args.json:
            print(json.dumps({"docs": [
                {"file": d["file"], "lines": d["lines"], "blob": d["blob"],
                 "role": d["role"],
                 "sections": [{k: s[k] for k in ("level", "title", "start", "end",
                                                 "own_end", "cites", "maybe")}
                              for s in d["sections"]]}
                for d in docs], "skipped": skipped}, ensure_ascii=False, indent=2))
        else:
            print_doc_index(docs, str(facts.get("feature") or spec_dir.name), skipped)
        return 0

    if args.next_tag:
        tag, last = next_revision_tag(facts)
        print(tag)
        print(f"last in `dates.revisions`: {last}" if last
              else "`dates.revisions` has no numbered tag", file=sys.stderr)
        return 0

    if args.get is not None:
        blocks, missing = get_entries(facts_path.read_text(encoding="utf-8"), args.get)
        if missing:
            print("--get: no such registry key: " + ", ".join(missing)
                  + " (see --index)", file=sys.stderr)
            return 2
        print("\n".join(blocks))
        return 0

    if args.index:
        text = facts_path.read_text(encoding="utf-8")
        lines = registry_index(text)
        print(f"# index — _facts.yml ({text.count(chr(10))} lines, "
              f"blob {git_blob(text.encode('utf-8'))[:7]})\n")
        print("Read an entry by its span: offset = first line, limit = last - first + 1."
              "\n")
        print("\n".join(lines))
        return 0

    read_str = None
    if args.read_line is not None:
        read_str, missing = read_line(facts, spec_dir, repo_root, args.read_line)
        if missing:
            sys.exit(f"--read-line: no such file under {spec_dir} or {repo_root}: "
                     + ", ".join(missing))

    edits_str = None
    if args.edits_line is not None:
        try:
            edits_str, missing = edits_line(spec_dir, repo_root, args.edits_line)
        except ValueError as exc:
            print(f"--edits-line: {exc}", file=sys.stderr)
            return 2
        if missing:
            sys.exit(f"--edits-line: no such file under {spec_dir} or {repo_root}: "
                     + ", ".join(missing))

    if args.entry is not None or args.read_line is not None or args.edits_line is not None:
        if args.entry is not None:
            log_path = spec_dir / "_log.md"
            last = 0
            if log_path.is_file():
                raw = log_path.read_text(encoding="utf-8")
                clean = re.sub(r"<!--.*?-->", lambda m: "\n" * m.group(0).count("\n"), raw, flags=re.S)
                heads = list(re.finditer(r"^## (R(\d+))\b(.*)$", clean, re.M))
                for h in heads:
                    last = max(last, int(h.group(2)))

            if args.entry:
                m = re.fullmatch(r"R?(\d+)", args.entry)
                if not m:
                    print(f"--entry: {args.entry!r} is not a valid round id (expected R<n>)", file=sys.stderr)
                    return 2
                n = int(m.group(1))
                if n < last:
                    print(f"--entry: R{n} is lower than last round R{last}", file=sys.stderr)
                    return 2
                entry_id = f"R{n}"
            else:
                entry_id = f"R{last + 1}"

            entry_date = (today or datetime.date.today()).isoformat()
            print(f"## {entry_id} · {entry_date} · {args.agent} · {args.mode}")
            print(f"add `**Log read through:** R<k>` yourself — the log's last round is R{last}", file=sys.stderr)
            print(f"a revision this round is `{next_revision_tag(facts)[0]}` "
                  "(`--next-tag`)", file=sys.stderr)

        if read_str is not None:
            print(read_str)
            if not args.read_line:
                print("every file of the set is listed — `Read:` claims the ones you "
                      "opened. Drop the rest, or name them: --read-line FILE ...",
                      file=sys.stderr)
        if edits_str is not None:
            print(edits_str)

        return 0

    if args.rotate_plan:
        code, msg = rotate_plan(facts, spec_dir, today=today)
        if msg:
            if code == 0:
                print(msg)
            else:
                print(msg, file=sys.stderr)
        return code

    f, c, in_scope, deferred, prose, tree, checkout = run_mechanized_checks(
        facts, spec_dir, repo_root, root_is_real, today=today,
        declared_status=declared_status, as_status=args.as_status,
    )

    baseline_dict = None
    if args.baseline:
        new_cnt, base_cnt, gone_entries = apply_baseline(f, loaded_baseline)
        baseline_dict = {
            "file": args.baseline,
            "new": new_cnt,
            "baseline": base_cnt,
            "gone": len(gone_entries),
            "gone_findings": gone_entries,
        }

    audited_as = (args.as_status if args.as_status
                  and norm(args.as_status) != norm(declared_status) else None)
    matrix = (None if args.no_matrix or not prose
              else correspondence(facts, prose, in_scope))
    # Under --as-status the preview already IS the list; the count would repeat it.
    ready = None if audited_as else ship_readiness(facts, today)

    if args.write_baseline:
        try:
            write_baseline(f, facts, args.write_baseline)
        except OSError as exc:
            print(f"--write-baseline: cannot write {args.write_baseline}: {exc}", file=sys.stderr)
            return 2
        report(f, c, facts, in_scope, deferred, prose, args.json,
               declared_status=declared_status, audited_as=audited_as, today=today,
               matrix=matrix,
               tree=(checkout, tree.label) if tree.label else None,
               baseline=None, full=args.full, ready=ready)
        return 0

    return report(f, c, facts, in_scope, deferred, prose, args.json,
                  declared_status=declared_status, audited_as=audited_as, today=today,
                  matrix=matrix,
                  tree=(checkout, tree.label) if tree.label else None,
                  baseline=baseline_dict, full=args.full, ready=ready)


if __name__ == "__main__":
    raise SystemExit(main())
