# feature-spec

An agent skill for writing **multi-doc feature specs that cannot contradict themselves** — and, more importantly, that cannot quietly ship a claim nobody ever verified.

A feature spec is rarely one file. It is a set: a master plan for the approver, an implementation doc for whoever builds it, a requirements doc for whoever owns the other side. The same facts — timeouts, contracts, endpoints, test baselines, dates — get copied into all three and drift. This skill puts every shared datum in one registry (`_facts.yml`) and makes auditing mechanical: *does any doc contradict the registry?*

Then it goes one step further, because that check has a hole in it:

> Verbatim copy guarantees the docs agree with the registry. It guarantees nothing about the registry. A false root cause copied into three docs is three consistent lies, and the audit reports `clean`.

That is not hypothetical — it is where this skill came from. A spec passed its audit, shipped, and its stated root cause turned out to be impossible. So every claim in the registry now declares **how it is known**, and a separate mode exists to ask whether the registry is actually true.

## Install

As a Claude Code plugin — one install for every project, pinned to a released version:

```bash
claude plugin marketplace add CesarRivasP/feature-spec
claude plugin install feature-spec@feature-spec
```

or, in a session, `/plugin install feature-spec --marketplace CesarRivasP/feature-spec`. To pin a release instead of tracking the latest one, add the marketplace at its tag: `claude plugin marketplace add CesarRivasP/feature-spec#v1.31.0`. `claude plugin update feature-spec@feature-spec` moves to a newer release; `/reload-plugins` (or a new session) loads it. The plugin brings the skill and the three subagent tiers of `references/parallel.md` (`feature-spec:spec-strong`, `feature-spec:spec-mid`, `feature-spec:spec-cheap`).

**Do not also keep a copy in `.claude/skills/feature-spec`** — a project copy or a symlink to a checkout — once the plugin is installed: both load, both match the same requests, and a symlink to a working checkout hands every session whatever branch that checkout is on. Remove it:

```bash
rm <your-repo>/.claude/skills/feature-spec        # a symlink: removes the link only
```

Without the plugin system (or for non-Claude agents such as Antigravity, Codex or OpenCode), copy or clone the folder instead (per project, `~/.claude/skills/`, or `~/.agents/skills/`); pin with `git clone --branch v1.31.0 --depth 1 https://github.com/CesarRivasP/feature-spec.git`. Restart the session so the skill is picked up. No MCP servers: the skill is markdown, YAML and Python scripts.

The scripts need only `python3` (3.9+) and `git`. They read YAML with the PyYAML installed on the machine when there is one, and otherwise with the copy bundled in `scripts/_vendor/` (PyYAML 6.0.3, pure Python, MIT) — nothing to `pip install`. Installing PyYAML yourself (`python3 -m pip install --user pyyaml`) only adds its C loader, which makes `audit` faster on large sets.

## Evals: does the skill change what an agent does?

`evals/` holds four cases — `audit`, `sync`, `handoff`, `new` — each run by `claude plugin eval` twice: with the plugin and without it. A case sets up a throwaway git repo from `tests/fixtures`, gives the agent one task and checks what it did (which scripts it ran, what the files say afterwards), not what it said.

```bash
evals/run.sh              # 1 run per case
evals/run.sh --runs 3     # before a release
```

Each run is a full Claude Code session on your own login: with a claude.ai plan it uses your plan's quota (the `$` in the report is an estimate); with an API key it is billed. One pass of the suite is about $2 estimated. First measurement (v1.28.0, 1 run each):

| case | with | without | what differs |
|---|---|---|---|
| new | 1.0 | 0.0 | without the skill the set is never scaffolded |
| sync | 1.0 | 0.67 | without it a `derived` doc gets patched by hand |
| audit | 1.0 | 0.71 | without it the agent reads everything instead of `--open` |
| handoff | 1.0 | 1.0 | the fixture's own log already teaches the stub rule |

## Set up the profile (once per repo)

The skill keeps two files apart, deliberately:

- **`_facts.yml`** — one per feature. *What is true about this feature.*
- **`_profile.yml`** — one per repo (or per app in a monorepo). *How this repo finds out.*

Copy the starter matching your stack and fill it in:

```bash
cp .claude/skills/feature-spec/profiles/android-native.yml docs/features/_profile.yml
```

```yaml
repo: my-app                      # basename of the git root — detects a profile copied in from elsewhere
app: null                         # in a monorepo, the app this profile governs
stack: android-native
prose_language: en                # generated docs' language; numbering never changes

app_id: com.example.app
log_tag: FEATURESPEC

commands:                         # {app_id} {log_tag} {path} are substituted at use time
  tests:        "./gradlew testDebugUnitTest"
  tests_expect: "BUILD SUCCESSFUL"
  device_log:   "adb logcat -s {log_tag}:D"
  force_stop:   "adb shell am force-stop {app_id}"
  file_tracked: "git ls-files --error-unmatch {path}"

gap_sweep_layers: [android-native]
deep_review_agent: null
```

Every command the skill emits — into evidence, into a phase's verification line, into a log filter — comes from here. Nothing is invented per feature. `null` where your repo has no equivalent is correct; a *guessed* command is worse than none, because it gets copied into every doc and then executed.

**The starters are starters.** Copy them, never fill them in place — a real `app_id` written into `profiles/` leaks into every project using the skill. And **delete what you don't need**: the profiles and the `gap-sweep-<layer>.md` files are independent and disposable. An Android developer keeps `android-native.yml` and `gap-sweep-android-native.md` and removes the rest; nothing else references them.

## Modes

| mode | asks | catches |
|---|---|---|
| `new <slug>` | is this worth building? | scaffolds the registry + doc 01, after a gap sweep and a batch of intake questions |
| `review <slug>` | if this is built literally, what breaks? | rate-limit dead ends, unauthenticated writes, PII, silent fallbacks, stack-specific hazards |
| `implement <slug>` | — | writes docs 02, 02e and 03, once the plan is confirmed |
| `audit <slug>` | do the docs agree with the registry? | contradictions, drift, orphan facts, dangling cross-refs, broken anchors |
| `sync <slug>` | did a changed fact reach every doc? | replaces changed registry values across in-scope docs (dry run by default, `--apply` writes; never touches `legacy`/`derived` docs or `_log.md`) |
| `verify <slug>` | **is the registry true?** | a root cause that was reasoned, never observed; records acceptance attempts in bulk (`facts.py add-attempt`) |
| `ship <slug> --tag <tag>` | is it allowed to say it shipped — and then say it once | the six hand edits and three re-stamps a flip to `shipped` cost; the release URL living in a YAML comment; supports lightweight post-RC tweaks via `tracking.rc_deltas[]` |
| `handoff <slug>` | who touched this, against which version? | an agent reviewing its stale context instead of the file on disk |
| `view <slug>` | what does this set actually look like? | a guessed root cause reading exactly like a measured one |

`verify` is the only one that can fail after a clean `audit`. `status: shipped` is gated on it: the set may not claim to have shipped while the defect it blames is still `basis: asserted`. `ship` runs that gate and, when it passes, makes the flip — registry, revision, changelog, the log lines — in one command.

When the checkout is on another branch than the one the registry names, `audit` reads code paths — anchors, declared files, `source_tree:` globs, validators — from `tracking.branch` (or `shipped_in` once shipped) and says so in its header: a test file that exists on the feature branch is not missing because `main` is checked out.

### Two stages, not one

`new` writes the registry and doc 01 — the decision surface. `implement` writes docs 02, 02e and 03 — the build. In between, you argue about the plan.

The split is measured: across four real sets, docs 02 and 03 are **71-83%** of the prose, and they are the part invalidated wholesale when the plan changes — doc 01 gets edited, doc 02 gets rewritten. A plan gets bounced two to four times before anyone commits to it, so writing them up front pays for that prose repeatedly and, worse, keeps ~75% of the set in existence during the window where decisions are still moving. That window is where prose goes stale: one cancelled decision left **14 stale promises** across a set already written out in full, including a step telling an operator to create a monitor that had been cancelled.

`implement` refuses to run until `review` has been dispositioned, the user has confirmed (the `draft` → `reviewed` flip *is* the record), and every `changes[]` entry carries a `kind:`. For a decision already made, `new <slug> --with-build` runs both.

### Auditing a set

```bash
python3 scripts/audit.py docs/features/<slug>/
```

The protocol's checks are good; the problem was that **an agent runs the ones it remembers**. A rough version of this script, run against three sets that had each already passed a "clean" hand audit against the same protocol, found 12, 11 and 7 findings — broken anchors, a corrupted top-level key, orphan ids. None subtle.

It runs every check a program can run and prints the rest under `REQUIRES A HUMAN PASS`, so a skipped check is visible rather than silent.

It also prints the **correspondence matrix** — each registry datum against each doc, as a count of verbatim citations — from the same code that draws it in `view`. An agent used to build that table by hand, one search per datum per doc; now it reads the empty cells, which are what check 1 has to judge. `--no-matrix` leaves it out on a re-run.

For fast navigation and release gates, `audit.py` also exposes:
- `--open [--compact]` — only items still demanding action (undispositioned findings, open defects, due risks, unsigned criteria, deferred changes) with the doc spans that cite them.
- `--index` / `--get KEY [...]` / `--doc-index [--cites KEY ...]` — line-span maps of `_facts.yml` and the docs so a round reads targeted sections instead of whole files.
- `--write-baseline FILE` / `--baseline FILE` — report and fail only on *new* findings in a set carrying old drift.
- `--preflight <dir> [<dir> ...] [--require-shipped] [--json]` — concise multi-spec gate before PR merge, release tag or export: exits `1` on any `CONTRADICTION`, any expired `accepted.until:` (even while `implementing`), or any non-`shipped` set when `--require-shipped` is passed.

Four of those checks — 3, 4, 8 and 13 — narrow the search before handing it over: the script prints a short list of **candidates** under the check they belong to. A candidate is not a finding and never appears in `## Findings`: it has no severity yet, and inventing one would make the verdict count things nobody has judged. Read the candidate list instead of re-reading the documents, and decide each one — the exception that legitimises it is usually a note the script cannot read. It never executes `evidence.cmd`: a registry is a data file that travels between repos and agents, and running commands out of one because it says they are safe is what an auditor must not do.

An optional follow-up step reorders that candidate list:

```bash
python3 scripts/triage.py docs/features/<slug>/
```

It asks one bounded question per candidate — is this the real thing, or one of the exempt shapes the protocol names in prose — and sorts them into `keep`, `uncertain` and `suppressed`, so the ones worth a document read come first; suppressed candidates are still printed, because a list nobody is told to read is the failure the human pass exists to close. It writes no finding and assigns no severity. Ranking needs the `typesafe-sdk` package and an API key, and having neither is a supported state rather than an error: the run prints the same candidates unranked, which is a complete answer, since `audit.py` computed them offline before anything was sent anywhere. `--check-setup` reports what is installed and what is missing.

### Reading a set

```bash
python3 scripts/render.py docs/features/<slug>/ --open
```

One self-contained `view.html` — no network, no build step, no account. It shows what the markdown cannot: `basis:` as a chip on every claim with its evidence attached, each registry datum marked where it is cited in prose (clickable both ways), `changes[]` next to `related_docs[]`, the defect board, the correspondence matrix, and `_log.md` as a timeline. Dangling cross-refs render red; registry facts nobody ever cited are counted on the front page.

It is a derived artifact — edit the registry, re-render. Sharing it means sending the file.

## The idea that holds it together

Every registry entry that claims something about the world declares its basis:

```yaml
tests_baseline:
  basis: measured
  evidence: { how: shell, cmd: "<commands.tests>",
              date: 2026-08-03, value: "280/280 passing (28 files)" }

defects:
  - id: D3
    role: root_cause
    claim: 'row 0 never mounts because the list clamps the initial render region'
    basis: asserted
    falsified_by: 'a log line proving row 0 DID mount while focus still died'
    log_line: 'FEATURESPEC.mount id=<uid> row=0'
```

`measured` needs evidence — a command and its verbatim output. `asserted` needs a falsifier — the concrete observation that would kill the claim. `decided` is a choice, with no truth value to check.

And `measured` is a **run**, not a number. Those four fields say what came back; they say nothing about how many times you looked, what varied while you were looking, or whether the run happened at all — and each of those has cost a retraction:

```yaml
limits:
  degradation_threshold_tiles:
    basis: measured
    evidence: { how: device, cmd: "<the numbered procedure>", date: 2026-09-15,
                value: 3, n: 5, spread: "0..308 fallas",
                conditions: { stream_bitrate_bps: 8200000, resolution: 1920x1080,
                              build: production-release-1.4.3 } }
```

- **`n:` and `spread:`** — a single run reported as a bare value is indistinguishable from a settled constant, and that is how it gets cited. `n: 1` is legitimate; a *silent* `n: 1` is three retractions. Cited from another set, it is a finding.
- **`conditions:`** — what you did not control. Which axes vary is a property of the repo, so the required keys live in `_profile.yml conditions_required:`. Two entries linked by `depends_on:` whose conditions disagree is a contradiction: the comparison crossed a variable nobody held fixed.
- **`outcome: aborted_no_conditions`** — a run whose precondition could not be met produces no datum. `basis:` stays `asserted`, there is no `value:`, and it is not reinterpreted afterwards.
- **`absence:` + `emits:` + `sample_rate:`** — an empty query is not evidence of non-occurrence. The check before "this does not happen in production" is *does the path emit?*, never *is there a signature?*.

This is not only for numbers. A behavioral claim ("the framework focuses the first item"), a file-state claim ("not committed yet"), and the reason an alternative was discarded are all claims, and all get a basis. Three of the four modes exist to keep them honest:

- an `asserted` claim with no `falsified_by` is a **finding**;
- a `falsified_by` with no log line that could produce it is a **finding** — the instrumentation is part of the spec, not something bolted on when the first device run comes back inconclusive;
- an alternative discarded by *reasoning* records what it depends on, so when a premise dies, `verify` puts that alternative back on the table instead of leaving it rejected for a reason that no longer holds.

Unknowns are fine. **Unmarked** unknowns are the defect.

## Asking instead of inventing

The other half of the same problem: anything only you know — a rate limit, an external owner, a Definition of Done, whether a defect is the root cause or a symptom — gets **asked**, in one batch, before any prose exists. Each question ships a default detected from the repo, so you confirm rather than supply. And nothing is asked that a command could answer: owners come from `git shortlog`, test counts from running the tests, file state from `git ls-files`.

An invented value is indistinguishable from a measured one once it is copied into three docs, and the audit will call it clean.

## Passing a set between agents

A common workflow is to have one model draft the plan, a second review it cold, and the first disposition which of the second's findings actually hold. The failure there is not a missed edit — it is an agent **reviewing its own context window instead of the file on disk**, a picture that may predate the last two rounds, and confirming or rejecting a finding against a version that no longer exists. Nothing in its output says so.

`_log.md` is an append-only record, one entry per round:

```markdown
## R3 · 2026-08-19 · claude-opus-5 · validate
**Read:** 02-implementation-and-e2e.md (487 lines, blob 3f9a12c) · _facts.yml (129 lines, blob 8b2e004)
**Log read through:** R2
**Dispositions:**
- R2-F1 `doc02 §3.2 rate limit absent from registry` → **confirmed**. `limits.resend` was missing; added.
- R2-F2 `D3 root cause is wrong` → **rejected**. Ran the test command on 2026-08-19: `280/280 passing`.
  Kept as R2-F2-dead so R4 does not re-raise it.
**Edits:** `_facts.yml limits.resend` (new) · `02` §3.2
**Still open:** D5 `basis: asserted` — no hardware. G1 blocks `status: shipped`.
```

> **The log is read from disk before anything else, and it outranks the context window.**
> If your context disagrees with the log, your context is stale.

The field that does the work is `Read:` — line count **and** blob hash of every file opened, via `git hash-object`, which needs no commit or staging and works on spec sets that are deliberately never committed. `audit.py <dir> --read-line [FILE ...]` prints the whole line, measured the way the audit will re-measure it. It turns "I reviewed doc 02" from an unfalsifiable statement into one anyone can check in a single command, which is the standard every other claim in this skill is already held to. An audit check compares the recorded hash against the file: a mismatch means someone edited without logging, and the next round is about to review a version no entry describes.

Rejected findings stay in the log with the evidence that killed them, for the same reason `verify` keeps dead hypotheses. A rejection with no command output behind it is a finding surviving in disguise, and is itself a finding. An external model with no filesystem gets its entry transcribed, and the entry says so plus what it was actually shown — a finding raised against a pasted excerpt was made without the preamble and the surrounding phases.

It does not remove the bias of a model validating a critique of its own work. It makes it visible: across a few features you can read the ratio directly.

## Extending it

Two extension points, both plain files:

- **A profile** (~20 lines) teaches the skill how a new stack verifies things.
- **A gap-sweep layer** (~40 lines) teaches it what that stack can uniquely break — exported components and background limits on Android, RLS and webhook replay on a BaaS, dead D-pad focus on TV.

A stack with no layer yet is reported as a **stated blind spot**, never as a clean sweep.

## Files

```
SKILL.md                              entry point: the router — what each mode does and refuses, the rules that decide most rounds
references/
  mode-<name>.md                      one per mode (new, review, implement, audit, verify, ship, sync, handoff, view): the full procedure
  rules.md                            the rules every writing mode is held to
  intake.md                           what to ask before writing anything
  handoff.md                          the append-only _log.md for sets passed between agents
  evidence.md                         the basis/evidence contract, the verify mode, the gates
  audit-protocol.md                   the checks a person judges, the index of the rest, severity taxonomy
  audit-checks-script.md              full text of every check audit.py settles alone — read when a finding needs explaining
  gap-sweep.md                        the review checklist (base, stack-agnostic)
  gap-sweep-android-native.md         layer: manifest, intents, permissions, Doze, R8, Room
  gap-sweep-web-baas.md               layer: webhooks, RLS, edge functions
  gap-sweep-mobile-tv.md              layer: D-pad focus, low-end memory, playback lifecycle
  gap-sweep-payments-onprem.md        layer: payment middleware over a third-party ERP, on-prem
  gap-sweep-web-3d-client.md          layer: client-side WebGL / Three.js / react-three-fiber
  doc-pattern.md                      the 4-doc pattern, splitting, heading language
  implementable.md                    how to write doc 02 for a context-free executor
  render.md                           what the HTML view reads, its invariants, the gates it surfaces
  parallel.md                         splitting a mode across subagents by tier; runners claude / agy / inline
agents/
  spec-strong.md · spec-mid.md · spec-cheap.md   read-only tier definitions to copy into .claude/agents/
scripts/
  audit.py                            the mechanized checks, navigation indexes (`--open`, `--index`, `--doc-index`, `--get`) and multi-spec `--preflight`; shares its registry core with render.py
  new.py                              scaffolds a new set (profile walk, siblings, minimal registry, R1 log stub, doc 01 headings)
  sync.py                             propagates changed registry values into in-scope docs (dry run by default, `--apply` writes)
  facts.py                            add-attempt: appends one or many acceptance attempts atomically as text, comments and flow style intact
  ship.py                             the flip to `shipped`: gates first, then the six edits and the log lines, once
  rotate.py                           executes `_log.md` rotation planned by `audit.py --rotate-plan`, verifying byte-for-byte reassembly
  render.py                           the renderer: spec set -> one self-contained view.html
  triage.py                           optional: ranks audit.py's candidates so the real ones read first
  gap_prescan.py                      optional: Gemini Decision 2 pre-gate (base gap-sweep risks, cross-doc prose contradictions, acceptance coverage, Doc 02 executability score); 1-line exit-0 skip when unconfigured
tests/                                one fixture per check, each reproducing the failure it exists for
                                      test_audit.py · test_facts.py · test_gap_prescan.py · test_new.py · test_perf.py · test_render.py · test_rotate.py · test_ship.py · test_sync.py · test_triage.py
templates/                            _facts.yml.tpl, _log.md.tpl + one .tpl per doc
profiles/                             _profile.yml.tpl + starters per stack
```

## A note on pairing this with `caveman`

This skill was written and iterated on while running [`caveman`](https://github.com/mattpocock/skills) — an output-style skill that strips articles, hedging and pleasantries from the agent's replies. Recommended, with one boundary that matters.

**Where it helps: the conversation.** Three of the four modes produce *reports* — an audit's findings list, a gap sweep's one-line-per-gap output, a verify reconciliation. Those formats are already specified as terse and scenario-first: `doc0X §sec: TAG: what mismatches. fix.` and *no failure scenario, not a finding*. A compressed reply style pushes in the same direction, and the effect is real when a `--deep` audit comes back with twenty findings: what you read is the mismatch and the fix, not the framing around them.

**Where it must not reach: the artifacts.** The docs, the registry, and the intake questions are not conversation. Doc 02 is written for an executor with no context, where a dropped article in a numbered device procedure is exactly the ambiguity this skill spends a whole reference file forbidding. Registry prose — `claim:`, `falsified_by:`, `acceptance[]` — is copied verbatim into three documents, so compression there propagates and then gets audited as a shared datum. `caveman`'s own rules already carve this out (it disables itself for multi-step sequences where fragment order risks a misread); the point is to notice that a generated spec is *always* that case. **Terse in the terminal, complete in the files.**

**What it does not do: improve the analysis.** It is an output style. It changes how findings are worded, not whether they were found — a compressed wrong answer is still wrong, and reads more confident. Stating otherwise in this particular README would be the exact defect the skill exists to catch: a pleasant, plausible claim that nobody measured. Use `caveman` because the reports are easier to read, which is a real benefit and enough of one.

## If your repo syncs `docs/features/` somewhere

Changing the layout convention is a change with downstream consumers, and they fail quietly.

This skill moved from flat specs (`docs/features/<slug>-01-….md`) to one directory per feature (`docs/features/<slug>/…`). A repo using it had a vault-sync manifest matching `docs/features/*_facts.yml` — after the migration that pattern matched **zero files**. Nobody noticed, because the `.md` files travelled under a different pattern, so the sync reported success while every registry stayed behind. The result would have been three documents per feature citing values from a source of truth that was not there: it looks complete and is not.

If anything outside this repo reads `docs/features/`, check its patterns when you adopt or change the layout.

## Releases

| version | what it added |
|---|---|
| [**v1.31.0**](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.31.0) | Optional Gemini Decision 2 pre-gate (`scripts/gap_prescan.py`), hardened for public/offline use. Sends `_facts.yml` + in-scope docs once as a shared input prefix via a single `genai.Client` and runs parallel `noul` checks (6 base `gap-sweep.md` risks, cross-doc prose contradictions, `acceptance[]` coverage) plus a `score` rubric for Doc 02 executability, flagging items above `--threshold` (`0.60`) for generative scenario/fix writing while keeping deterministic parity (`contracts.*`, cross-refs, `verified.cmd`) in `audit.py`. Completely optional and zero-impact: if `google-genai`, Decisions API support, or `GEMINI_API_KEY` is absent (or on API failure), emits a 1-line notice and exits `0` so the conventional flow runs unchanged. Confines `_facts.yml` and `docs[].file`/symlinks via `render.confined()`, redacts secrets in errors, documents the Free Tier privacy boundary (no confidential/NDA specs), and ships offline suite `tests/test_gap_prescan.py` wired into CI. |
| [**v1.30.0**](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.30.0) | Batch AC closeout, multi-spec release preflight, and lightweight post-RC deltas. From a release audit where 17–56 `written` criteria stalled `ship.py`, an expired `accepted.until:` sat undetected on an `implementing` set, and a set with contradictions passed export unchecked. **`scripts/facts.py add-attempt`** now accepts one or many criterion IDs (`<AC1> [<AC2> ...]`) in a single atomic text edit — validating all IDs upfront, preserving comments, handling partial idempotency and `--status` updates without duplicating attempts, running one round-trip + check 26 gate, and emitting one `**Edits:**` stamp. **`scripts/audit.py --preflight <dir> [<dir> ...] [--require-shipped] [--json]`** runs a concise multi-spec gate sharing `run_mechanized_checks()` and `expired_accepted_risks()`: exits `1` on any `CONTRADICTION`, expired `accepted.until:` (on any stage, not only `shipped`), or non-`shipped` status when `--require-shipped` is set. **`tracking.rc_deltas[]`** (`{ commit\|pr, date, what, because }`) records post-RC field tweaks with commit traceability (validated by check 28, exempt from check 45) without rewriting docs 02/03 line by line and without weakening G1. |
| [**v1.29.0**](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.29.0) | Ship readiness during the work, not at the end. From one real ship that `ship.py` refused with 23 blockers at once after 31 rounds of `implementing`. The verdict line of an `implementing` set now carries `ship-ready: N blockers` (the same function `ship.py` refuses on) plus the planned entries with no `built_on:`, and `--open` prints it too. **Check 47:** `changes[].fixes: [D1]`; once every fixing change is built and the defect is still `open`, DRIFT. **Check 48** (candidate): `kind: planned` entries with no `built_on:` whose file has commits since `dates.drafted` / `tracking.base_sha` (validated before it reaches git). **Check 49** (candidate): decisions dated after the tests doc's `regenerated_on:` that it never names; `untested_because:` opts one out. Check 20 no longer reports undated later-phase files as missing while a set that dates what it builds is `implementing` (#54). `--next-tag` prints the next revision tag. Accepted risks sharing expiry and reason print once. `evidence.md` says what a red revert control may prove: the fix's efficacy by default, the cause only under four conditions. |
| [**v1.28.0**](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.28.0) | Runs anywhere `python3` does, and is measured. The scripts no longer need `pip install pyyaml`: they use the PyYAML on the machine when there is one and otherwise the pure-Python PyYAML 6.0.3 bundled in `scripts/_vendor/` (MIT, sdist hash checked against PyPI) — the same library, not a different parser. Found by the evals: in a clean environment every script failed on `import yaml`. A CI job now runs every suite with no PyYAML installed. `evals/` adds four `claude plugin eval` cases (audit, sync, handoff, new), each run with and without the plugin and graded on what the agent did — the scripts it ran and the files afterwards — not on what it said; `evals/run.sh` runs them with sane defaults. First measurement: new 1.0 vs 0.0, sync 1.0 vs 0.67 (without the skill a derived doc gets patched), audit 1.0 vs 0.71, handoff 1.0 vs 1.0. |
| [v1.27.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.27.1) | Registry edits go through the `Edit` tool. The rule said "exact string replacement with `assert count == 1`", and sessions read it as: write a Python heredoc and retype the YAML lines to replace from memory or from `rg`/`cut` output. Nested flow mappings got the wrong indentation, the assert fired and nothing was written — on one day 22 of 36 such edits failed, each a re-read and a retry. `SKILL.md` and `references/rules.md` now say to edit with `Edit` (which already refuses a missing or non-unique match) and to copy the old text from a `Read` of those lines; a script stays for many mechanical edits at once, its old strings also taken from a `Read`. |
| [v1.27.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.27.0) | feature-spec is a Claude Code plugin. Installing it by symlink to a checkout meant every session ran whatever branch that checkout was on — seven projects did, and for a day they loaded unreleased code. `.claude-plugin/plugin.json` and `marketplace.json` let it install pinned to a release (`claude plugin marketplace add CesarRivasP/feature-spec`, `claude plugin install feature-spec@feature-spec`; `#v1.27.0` pins a tag), with the version and commit recorded and updates only on `claude plugin update`. The skill stays at the repo root; its scripts and references are addressed from `${CLAUDE_SKILL_DIR}`, so the same `SKILL.md` works as a plugin and as a plain skill folder. The three subagent tiers register as `feature-spec:spec-strong` / `-mid` / `-cheap`. Always-on cost about 280 tokens per session. CI runs every test suite and checks that the plugin validates, installs and loads one skill and three agents. |
| [v1.26.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.26.0) | Doc 02 checked against the code, and the audit 2–5× faster. Check 46 (candidates, `implementing`/`shipped` only): a fenced block of doc 02 that names exactly one repo file and no longer appears in it at the branch the set names — the real case is a guard added to the code that the doc never got, so whoever rebuilt from the doc reintroduced the bug. Blocks are never replaced (doc 02 stays paste-ready); `diff` blocks, blocks marked `antes:`/`before:` and the before-part of a block that shows both are skipped, a comment that elides splits the block, an excerpt of keys in a data file is not stale, comment prefixes follow the language. On real sets: 19 → 6 candidates after measuring, and a second-model review whose five false negatives (reordered lines, a comment starting with "before", a file named `old-…`, CSS custom properties, a lax match against `changes[]`) are each a test. Speed: git reads through one `git cat-file --batch` process, the datum regex built per doc, the C YAML loader with unchanged `line:col` errors, and a token set for check 21; `tests/test_perf.py` generates a 312 KB / 16-doc set and asserts byte-identical output against the old paths (54 s → 9.6 s); on real sets 4.2 s → 0.85 s for the largest. |
| [v1.25.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.25.0) | Less repetition in the audit, and a warning for history kept inside the registry. Findings of one check and one message print once — `DRIFT ×N:` with the message, values every member shares written as they are, then every member with only the values that differ — so 32 DRIFT on a real set no longer print 32 times; counts, exit code, `--json` and `--baseline` are unchanged and `--full` prints each (14.5 KB → 10.4 KB on that set). Check 45 (`POLISH`) flags history inside entries: a key whose name ends in a date (`outcome_2026_09_04`) and a `note:` over 600 characters, with the fix to move it verbatim to the `_log.md` round that produced it. It never reads the prose the rules keep in the registry (`outcome`, `correction`, `accepted`, `conditions`, `claim`, `item`, `value`, `attempts`), a `note:` next to a `correction:` (evidence.md puts the story there) or a dated number. Reviewed by a second model; its two bugs are tests. |
| [v1.24.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.24.0) | Two scripts for the mechanical half of two modes, `--open` that points into the docs, and a return contract for subagents. `scripts/new.py` scaffolds a set — profile walk, sibling list, a registry with only template keys, `_log.md` with the R1 stub, doc 01's headings in the profile's language — runs `audit` on it, and refuses if any of its three files already exists. `scripts/rotate.py` executes the `_log.md` rotation that `--rotate-plan` only printed: it needs the rotation stub open, keeps a byte copy until the archive and the kept part reassemble the original exactly, re-reads the log right before replacing it, keeps its permissions and refuses a symlink; on the largest real log, 2888 lines became 273 plus a 2625-line archive, byte for byte. `--open` adds an `in:` line under each open entry with the doc spans that cite it, sure citations before `maybe` ones (`--compact`: a count, every item line within 80 characters). `references/parallel.md` §Return contract: runners that write a delivery file keep every finding there and return a summary of at most 40 lines; `claude` subagents stay read-only and return everything as text; `agy`'s JSON is redirected to the file by the main session. Reviewed by a second model; its blocker (new.py overwrote an existing `_log.md`) and seven other bugs are each a test. |
| [v1.23.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.23.0) | A map of the docs, so a round reads sections and not whole files. `--index` mapped the registry; the docs had nothing, and real sets carry up to 5.8k lines in 16 docs. `audit.py --doc-index` prints, per doc of `docs[]`, every heading with its line span and the registry entries that section cites on its own lines — by qualified key, by id, or by a datum's value — and `--cites KEY` inverts it: the sections citing an entry, as the span of the lines that cite it plus the section's full span. 20–32 KB for 230–450 KB of docs, under 0.7 s. A citation must name exactly one entry: a date shared by 23 fields cites none, a one-letter id (`D1`, `R2`) is listed as `maybe`, a number needs four digits and cannot be part of a decimal or a percentage. Fences, HTML comments, BOM and CRLF do not move a span; docs it could not read are listed as `skipped`. Reviewed by a second model, whose eight findings are each a test. |
| [v1.22.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.22.1) | `sync.py` works on a registry kept out of git. Run on the set that motivated v1.22.0, it exited 2: that set is in `.git/info/exclude`, and so are 36 of the 64 real sets on disk, so there was no old registry to diff against. `--init-base` writes `_facts.synced.yml`, a byte copy of the registry, once, when the docs match it; the base is now the first of `--from-file PATH`, `--from REF`, that snapshot, or git `HEAD`, and the first output line names it. A fully clean `--apply` moves the snapshot forward; a run that left an ambiguous value or skipped a doc keeps the old one, so the unapplied change shows again next time. Sets tracked in git behave as before. Checked on a copy of the real set: a renamed `changes[].file` replaced in both doc lines that cited it; a one-character value refused and listed with its lines. |
| [v1.22.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.22.0) | Less text per round, and `sync` becomes a command. Measured on the largest sets the skill has run on, the script output that lands in an agent's context was the cost, not the scripts' speed (1–5 s, under 70 MB). `audit.py --get KEY [KEY ...]` prints single registry entries with their line span instead of an `--index` + offset read; `--open --compact` cuts each open item to one line (31.8 KB → 8.6 KB on a 307 KB registry), while `--open` stays whole because `handoff --session` reads it; the human-pass block prints checks with candidates in full and every other check as one named line (−21 to −32% per audit), `--full` restores the descriptions. `scripts/sync.py` diffs the registry at a ref (default `HEAD`) against disk and replaces each changed value in the docs in scope: dry run by default, ambiguous values reported and never applied, `legacy`/`derived` docs and `_log.md` never written, a doc changed since the plan skipped, atomic writes. Reviewed by a second model before release, which moved `--compact` to opt-in and kept every human-pass check named. |
| [v1.21.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.21.1) | `--rotate-plan` printed `cd <spec dir>` unquoted in the block it asks you to paste: a path with a space (an iCloud vault under `Mobile Documents`) broke the chain at `cd`, and a folder name holding `$(…)` ran when pasted. The spec dir and the archive name are now `shlex`-quoted, with a test that rotates under `has space $(touch PWNED)/` and checks nothing ran. Fixtures and tests added in v1.21.0 no longer carry project names or device/run details from the set that motivated them. |
| [v1.21.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.21.0) | Six issues from a hackathon run (~15 rounds on two sibling sets, workers in git worktrees). Check 15 no longer calls a linked worktree a foreign checkout: `repo:` also matches the main checkout's name, and a copied folder is still a `CONTRADICTION`. `--edits-line FILE[=WHAT]` prints the `**Edits:**` line measured as check 16 re-measures it, and `--entry` opens the round stub; both are named in the implement, verify and sync rows, not only handoff. Check 16 accepts a file another set owns when the owner's `_log.md` records its current version, which retires the empty rounds that only carried a sibling's blob. `--write-baseline` / `--baseline` report only new findings (`N new / M baseline`) and fail only on a new `CONTRADICTION` or `DRIFT`. `scripts/facts.py add-attempt` appends an `acceptance[].attempts[]` entry as text, refuses anything the round-trip or check 26 would reject, and is idempotent; `round:` and `note:` are now documented attempt fields. `--rotate-plan` prints the cut, the archive name, the `Stage:` carry and one `&&` chain that checks the bytes before replacing `_log.md`; the cut rule now counts only `from ≠ to` as a transition and falls back to the last five rounds when the kept part would stay over half the limit. |
| [v1.20.2](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.20.2) | `--open` printed `D1 — expires in 11 days` with nothing under it while the audit printed `AC23: 1 attempt, last 2026-10-12 aborted_no_conditions — …` — the two built the risk line separately. One `format_closing_criterion` now serves both, `--open` lists each closing criterion under its risk (and in `--json` as `closing_criteria`), and an unsigned criterion says what it `closes` and how many attempts it carries. Seen on the real set the field was made for, the day after v1.20.0 |
| [v1.20.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.20.1) | `acceptance[].attempts[]` and `closes:` were reachable only from the template and `evidence.md`: a session reading `SKILL.md` and `mode-verify.md` — the mode in which a blocked attempt happens — had no way to know the fields existed. The `verify` row, the rules list, `rules.md`'s accepted-risk bullet and `mode-verify.md` now name them, next to the `aborted_no_conditions` rule they reuse |
| [v1.20.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.20.0) | Six observations from one session on two sibling sets — a multiview grid at R31 and the tiers set it cites — checked against the code before anything moved: one bug, two already answered, three gaps. **Check 16's disk comparison keyed file records by spelling** while the between-rounds comparison (v1.19.0) keyed them by what they resolve to: R1 stamping `_facts.yml` and R2 stamping `docs/features/<slug>/_facts.yml` after an edit raised a false `DRIFT` against R1's stale record, which is why a real set stamped both spellings on every line. Both halves now key by resolved path. **`audit.py <dir> --open`** prints what still demands action and exits without auditing: findings with no disposition, read from the log — a disposition in the same round, a list `R34-F1, R34-F2 → **confirmed**` and a `-dead` suffix all count — the deferred ones with what they wait on, open defects with days left, risks due, criteria not signed, deferred changes, the profile's command names; `--json` too. On four real sets it reports zero false open findings, after a first version reported four. `handoff <slug> --session` is that output plus the two git lines the registry cannot know, and the rotation cut is now everything before the last `**Stage:**` transition. **`acceptance[].attempts[]` and `closes:`**: a criterion that could not run records the attempt on itself, with the same `outcome: aborted_no_conditions` / `aborted_because:` words a measured entry uses, and `closes: D1` ties it to the accepted risk it would settle — the expiry block reads `defects.D1 — expires in 10 days` and, under it, `AC23: 1 attempt, last 2026-10-12 aborted_no_conditions — no live event available`. Check 26 validates the shape; `limits.ac23_attempt_2026_10_12` was the real case. **`_inbox/` and the `orca` runner** (`references/parallel.md`): briefs and deliveries as `_`-prefixed files beside the set, a template for each, and how a delivery becomes a round; check 9 was already blind to the folder. **Check 44, cross-set value parity**: a qualified citation of a sibling's entry carries that entry's current value verbatim in the same paragraph, or it is `DRIFT`; a qualified id the sibling does not define is `DRIFT` too, and `evidence.derived_from` may name a qualified sibling entry, which checks 30 and 35 now follow. Five real sets audit identically before and after. Built by five AGY workers under Orca, one worktree each, reviewed and merged in the main session |
| [v1.19.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.19.0) | Eleven observations from one session on a real set, verified against the code before anything moved; three were the priority and three were not bugs. **Checks 18, 20, 38, 39 and 43 read paths from the branch the registry names** — `tracking.branch`, or `shipped_in` once shipped — when the checkout is on another one: anchors, declared paths, `source_tree:` globs, `built_on:` files and `validated_in:` content all come from `git ls-tree` / `git show`, no checkout; the header says `checkout: X · spec branch: Y`, and the finding says which ref it read. Files the checkout does not track (an ignored `node_modules/` file, an untracked plan) stay on disk, since no branch carries them — the rule that removed all three provisional findings on four real sets, which then audit identically to before. Two false `CONTRADICTION`s about a test file that existed on the feature branch were the case. **Check 16 compares each entry's `Read:` with the version the previous entries left**, so an edit *between* rounds is caught even when the next round's stub recorded the new version faithfully: R9 left `_facts.yml` at 634 lines, R10 opened it at 633, a `tracking.pr` edit with no round. Run over five real sets it found one more of the same shape and nothing else, once files were matched by what they resolve to rather than how each round spelled them. Its findings now print the exact line expected (`**Stage:** <from> → <to> — …`), and `handoff.md` says the four labels are read literally. **`ship <slug> --tag <tag>`** (`scripts/ship.py`): the flip to `shipped` as one command — G1, check 14 and check 26 run as if already shipped and refuse naming the entry; then `status:`, `tracking.shipped_in` / `shipped_on` / `release_url`, the appended revision, doc 01's prepended changelog entry and `Estado:`, as text with every comment kept, and the `**Stage:**` and `**Edits:**` lines printed for the open log entry. Six hand edits and three re-stamps was the real cost. Papercuts: `absence: false` silences check 33 for a value that only reads like an empty result; a YAML syntax error in the registry prints `_facts.yml:<line>:<col>` with a caret and exits 2 instead of a raw `ComposerError`; `role: derived` for a PR body or release notes (`legacy` was semantically false); `status: shipped` with no `shipped_in:` is `DRIFT`. Not changed, on purpose: `docs[].stage` is the status a doc was written at and stays `draft` for doc 01; `current_state:` / `spec_kind:` / `gaps:` were never emitted by `new` — the template does not know them because the skill never did |
| [v1.18.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.18.0) | `review` can run in parallel, opt-in per repo (`_profile.yml parallel:`). Work is sorted by what it demands — judgment, derivation, transcription — into tiers `strong` / `mid` / `cheap`, and the profile maps each tier to whatever the runner can start: a Claude model or agent (`agents/spec-*.md`, read-only, with `model` + `effort`), or an AGY model id (`gemini-3.8-flash-high/-medium/-low`). Subagents write nothing; the main session writes every file and names each subagent in the log stub before starting any. Measured on one real set with two layers, `n: 1`: 101 s vs 158 s, 217k vs 97k tokens, and different findings rather than more — so it stays off unless waiting is the cost that matters. `references/parallel.md` |
| [v1.17.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.17.0) | `audit.py <dir> --index` prints the registry's table of contents: every top-level key and every entry with its line span, from the YAML parser's own marks, labelled with its enum fields. A round reads the entries it touches by offset instead of the whole file — a 142KB registry indexes in 6KB, a 307KB one in 11KB. Spans stop at the entry: the comment above it and the blank after it belong to neither |
| [v1.16.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.16.1) | Check 16's log-size `POLISH` counts bytes too: past 800 lines **or** 80KB, whichever comes first. A real log of long entries was 103KB — about 26k tokens — at 701 lines, and the line threshold alone let it through |
| [v1.16.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.16.0) | `audit-protocol.md` stops carrying what the agent is told not to do. The 26 `[script]` checks were 33KB of its 75KB, read on every audit by an agent the same file tells not to re-run them. They moved verbatim to `references/audit-checks-script.md`, read when one of their findings needs explaining; the protocol keeps the checks that need a person, plus an index of the rest by number and name. 75KB → 44KB per audit |
| [v1.15.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.15.0) | `SKILL.md` becomes a router. It was 51KB loaded on every invocation, whichever mode ran; it is 12KB now — the layout, the log-first rule, one table row per mode saying what it does and what it refuses, and the eight rules that decide most rounds. Each mode's full procedure moved verbatim to `references/mode-<name>.md`, and the rules to `references/rules.md`; a mode reads its own file before running and nothing else. Same words, in the file that needs them |
| [v1.14.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.14.0) | The tests leave doc 02. `02e-tests-and-e2e.md` (`role: tests`) holds Parte B, Parte C and the Definition of Done; `02-implementation.md` keeps Parte A and points each `Verificación fase N:` at the `02e` section that proves it. Four real sets had already made that cut by hand under four different names. The id is fixed at `02e` so phase splits (`02b`, `02c`, `02d`) sort before it; it inherits `02`'s preamble like a half and check 13 reads it like one. Sets written before it keep their tests in `02` — check 6 reads the Definition of Done from whichever doc holds it |
| [v1.13.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.13.0) | Two things every round did by hand that a program already knew. `audit.py` prints the **correspondence matrix** — each registry datum × each doc, counted — from the code that draws it in `view` (`trace_datums`, one implementation, so the two cannot count differently); the judgment pass reads the empty cells instead of rebuilding the table, and `--no-matrix` drops it on a re-run. `audit.py <dir> --read-line [FILE ...]` prints a log entry's `**Read:**` line — line count and blob per file, measured the way check 16 re-measures them. `kind:` and `where:` stop counting as datums: in one real set they were 70 of the view's 605 provenance marks, every `deferred` in prose lit up as a registry citation. Found while measuring: check 18 ran one recursive glob per bare anchor — 44 of 44.4 seconds on a monorepo with `node_modules`, now one walk and about 2; and `view` never returned on a table row with no header above it, a changelog whose rows were separated by blank lines |
| [v1.12.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.12.1) | The first real log rotation came back with two `DRIFT` the procedure had not anticipated: the last `Stage:` transition moved to the archive while check 16 reads `Stage:` from `_log.md` only, and the new archive was named in `Edits:` without the version check 16 asks of every set file. `references/handoff.md` §Rotating the log now carries the stage line and versions the archive, numbers the rotate entry after the last round instead of contradicting itself, opens it as a stub like any round, and verifies the split reassembles the original byte for byte |
| [v1.12.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.12.0) | The registry checked against the world, not only against the docs. A set used for 39 rounds audited `0 contradictions, 0 drift` almost every round while ten built components sat outside `changes[]` for fifteen of them. Check 38 compares a declared `source_tree:` with the disk; check 39 adds `changes[].built_on:` and reads it against the files and `status:`; check 43 greps a contract's `validated_in:` validator for every field, and `references/implementable.md` §Contract parity specifies the test that is the real bridge. Prose that stops being true without any value changing: `[PROVISIONAL: <ref> <date>]` fires when its entry moves (check 41), and `docs[].regenerated_on:` lists what a doc cites that moved since (check 42). Check 37: ids unique per container and across them, plus `reserved_ids:` for ids deleted before `retired` existed. Check 40: `dates.revisions[]` oldest first, changelogs newest first, same dates. Check 16's parsing half: round order, required fields, and every set file's `wc -l` + blob against the last entry that recorded it — the trace of a stub that never reached the disk; `_log.md` past 800 lines is rotated, never summarized (`references/handoff.md`). Check 27 rejects a defect `status:` outside `open | fixed | dead` — six real defects closed as `resolved` cascaded to nothing — and check 34 follows `changes[] depends_on:` to defects. A registry that uses none of the new fields gains only the vocabulary, id, order and log findings. Issues [#21](https://github.com/CesarRivasP/feature-spec/issues/21), [#22](https://github.com/CesarRivasP/feature-spec/issues/22), [#23](https://github.com/CesarRivasP/feature-spec/issues/23), [#24](https://github.com/CesarRivasP/feature-spec/issues/24), [#25](https://github.com/CesarRivasP/feature-spec/issues/25), [#26](https://github.com/CesarRivasP/feature-spec/issues/26), [#27](https://github.com/CesarRivasP/feature-spec/issues/27), [#28](https://github.com/CesarRivasP/feature-spec/issues/28), [#29](https://github.com/CesarRivasP/feature-spec/issues/29), [#30](https://github.com/CesarRivasP/feature-spec/issues/30), [#31](https://github.com/CesarRivasP/feature-spec/issues/31) |
| [v1.11.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.11.1) | Check 26 failed open on an `acceptance[].status` outside its vocabulary: the value matched no rule and passed `shipped` in silence. Two real sets carried `status: verified` — four criteria in a shipped research set, one in its parent — reading like `approved` and meaning nothing to the audit. Any value other than `written | executed | approved | retired` is now `DRIFT`, and `CONTRADICTION` once the set is `shipped`. It is not guessed into `approved` |
| [v1.11.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.11.0) | Five things a research set had to improvise by hand on its way to `shipped`, now in the registry and the audit. `--as-status <stage>` audits a set as if it were already at that stage, in memory and in place — the preview had been done on a copy outside the repo and came back with 54 findings, most of them anchors "missing" only because the copy was elsewhere; `--today` moves the date `accepted.until:` is measured against. `acceptance[]` gains `status: retired` (`retired_on:` + `retired_because:`): it does not block `shipped` and its citations keep resolving — three criteria had been deleted and their mentions rewritten by hand. Check 35, `evidence.derived_from:` — a conclusion read off measurements already in the registry inherits their `n:`/`spread:` instead of copying them, and is `measured` only while every source is; an asserted, missing, retracted or circular source is a `CONTRADICTION`. Check 36 makes `retracted_on`/`retracted_by` and `corrected_on`/`correction` first class: a citation leaning on a retracted entry without saying so is `DRIFT`, in this set and in any set citing it qualified; a citation of a corrected entry is a candidate, because on the real sets 7 of 9 cited a version already fixed in place. Accepted risks due within 14 days are listed apart and counted in the verdict. Also: `entorno:` in the template, for facts about an environment the feature runs inside and does not control, each with its own basis; gap-sweep layers `payments-onprem` and `web-3d-client`; and check 18 resolves anchors through route groups (`app/(tabs)/index.tsx`) and scoped packages (`node_modules/@d11/…`) without swallowing the paren of a parenthesised anchor. A registry that uses none of the new fields audits exactly as before |
| [v1.10.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.10.1) | v1.10.0 shipped `triage.py` with no test, and the omission was worst exactly there: the script's claim is that ranking is a layer and never a dependency — that with no SDK and no key the run still prints a complete list — and that path was the untested one. `tests/test_triage.py`, eight checks, none of which makes a call: `collect()` reproduces `audit.py`'s candidate list exactly, compared both ways against the report it prints, so a check silently narrowed and a candidate invented both fail; the fallback prints every candidate computed, because `suppressed` is a heading and not a filter; `--keep`/`--drop` are inclusive at the boundary and an unanswered candidate is `uncertain`, not suppressed; exits 0, 1 and 2 stay distinguishable for a caller; every generator reaches a question and check 8's two shapes get different ones; `line_at` returns nothing out of range rather than a neighbouring line. `Setup` is probed with `HOME` redirected, so the result does not depend on whether the machine running it happens to have a key |
| [v1.10.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.10.0) | `scripts/triage.py`, optional: v1.9.1 cut the four candidate generators down to what they should report, which fixed over-reporting but not reading order — a candidate list is still read top to bottom in the order `audit.py` emitted it, and the one that matters is as likely to sit last as first. The script asks one bounded question per candidate — is this the real thing, or one of the exempt shapes the protocol names in prose — and sorts them into `keep` / `uncertain` / `suppressed`. It writes no finding and assigns no severity: `audit.py` owns `## Findings`, and a probability is triage, never a verdict. Suppressed candidates are still printed, because a list nobody is told to read rebuilds the silent-skip failure `REQUIRES A HUMAN PASS` exists to close. It imports `audit.py` for the candidates rather than re-deriving them, so it can only reorder what the offline run already found — and with no `typesafe-sdk` and no API key it prints that same list unranked, which is a complete answer, not a degraded one: what is lost is reading order, not a check. `--no-model` takes that path deliberately, `--require-model` exits 2 rather than take it, `--check-setup` exits 1 reporting the gap |
| [v1.9.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.9.1) | v1.7.0's four candidate generators, measured against a corpus of real spec sets, over-reported on shapes the protocol already calls exempt — 114 candidates for four checks fell to 74, and one of the 114 pointed at a document that was correct. Check 3 conflated a contract entry's own descriptive keys (`note:`, `auth:`) with its fields — `{ fields: [...], note: "..." }` against a matching fence came back `missing {fields, note}` — and the strip now happens at the entry, never inside a payload, after a first by-name attempt turned 9 false positives into 13 different ones ([#15](https://github.com/CesarRivasP/feature-spec/issues/15)). Check 4 read a `§1–§5` legend as two dangling refs and a changelog row's enumeration as eleven; both now collapse ([#16](https://github.com/CesarRivasP/feature-spec/issues/16)). Check 8 read a pasted `package.json`/`tsconfig.json`/i18n bundle as an orphan contract — paste-ready doc 02 ships these by design — and now recognizes a named file, an unnamed manifest by its own keys, and a continuation fragment ([#17](https://github.com/CesarRivasP/feature-spec/issues/17)). Check 13's `dashboard` keyword was wrong 4 times out of 5 against an in-app screen; it now requires a named provider or collapses into a count ([#18](https://github.com/CesarRivasP/feature-spec/issues/18)) |
| [v1.9.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.9.0) | `changes[]` entries could rest on a `decisions.*` premise the same way a `defects[]` entry rests on another id, but a decision has no `status: dead` to cascade from — the convention is to edit `what:` in place, not mint a new key. An entry kept pointing at a directory a later decision had retired; nothing connected the two, so it rode through `implement` unchallenged. `decisions.*` gains optional `revised_on:`, `changes[]` gains optional `depends_on: [decisions.<key>]` + `reviewed_on:`. Check 34: `depends_on` names a decision revised more recently than the entry's own `reviewed_on:` → `DRIFT` |
| [v1.8.2](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.8.2) | Socket's audit of v1.8.1 flagged two real findings in `render.py`: a markdown link's URL reached the rendered `href` with no scheme check and quotes left unescaped (`[x](javascript:...)` survived verbatim), and `docs[].file` was joined onto `spec_dir` with no bound and its content *read* into the page — worse than `audit.py`'s check 20, which only checks existence. Every href/src now runs through a scheme allowlist, and `confined()` — the same guard v1.8.1 gave the anchor and profile checks — moved into `render.py` so `docs[].file` is bound before anything is read |
| [v1.8.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.8.1) | three checks joined a registry path onto the repo root and opened whatever came back — `docs/../../outside/x:9` resolved exactly as written, so an anchor reported a stranger's line count and a `profile:` was read, parsed and had its `repo:` printed in a finding. A registry travels between repos and agents; every path in it is now confined to the checkout before it is opened, same rule that already keeps `evidence.cmd` from running. Checks 15, 18, 20 |
| [v1.8.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.8.0) | a `measured` value said what came back and nothing about the run behind it. Four retractions, one shape — a run reported as a constant. `evidence:` gains **`n:`** and **`spread:`** (three retractions came out of `n=1` read as a settled number; the tier rises when it is cited from another set, which is where it stops looking like one run), **`conditions:`** for the axes the run did not control, with the required keys in `_profile.yml conditions_required:` — four events varied 2.3x in bitrate and no number in either of two related sets recorded which event produced it, and they were compared anyway — **`outcome: aborted_no_conditions`**, because a confound marked *before* a run and run anyway produces no datum and is never reinterpreted into a weak one, and **`absence:`/`emits:`/`sample_rate:`**, because the four player buckets reached Sentry through one `onError` the failure never raised: the check before "it doesn't happen in production" is *does the path emit?*, not *is there a signature?*. Checks 30-33, plus the gap sweep's §Concluding from silence |
| [v1.7.2](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.7.2) | check 14's `log_line` gate offered an out its own guard rejected. The DRIFT message says "or `log_line: null` to say it must be built", but the guard was `not e.get("log_line")` and `None` is falsy — so a defect that wrote exactly `log_line: null`, the declaration the message asks for, re-drifted every run, silenceable only by inventing an emitter. The guard now separates *key absent* (nobody considered instrumentation → DRIFT) from *`log_line: null`* (declared as must-be-built → clean), while a blank string still drifts. Same falsy-fallback family as v1.7.1, and the two `node.get("evidence") or {}` sites left in `audit.py` — which crashed the whole audit on a string `evidence:` — were coerced the same way ([#13](https://github.com/CesarRivasP/feature-spec/issues/13)) |
| [v1.7.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.7.1) | `evidence:` written as a string instead of the `{ how, cmd, date, value }` mapping crashed `audit`'s render with `AttributeError: 'str' object has no attribute 'get'`. `node.get("evidence") or {}` only falls back on a falsy value, so a non-empty string passed through to two call sites that call `.get()` on it. A malformed `evidence` is the exact drift the render gate exists to report — it now emits `measured but evidence lacks: how, cmd, date, value` instead of raising ([#12](https://github.com/CesarRivasP/feature-spec/issues/12)) |
| [v1.7.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.7.0) | a `[human]` check made the LLM re-read three whole documents to answer a question a grep can narrow to ten lines. Checks 3, 4, 8 and 13 now emit **candidates** — a third kind of output, printed under their check in `REQUIRES A HUMAN PASS`, never in `## Findings`, because a candidate has no severity yet and inventing one makes the verdict count things nobody has judged. Each stops where judgment starts: check 3 diffs key sets but cannot read the note that legitimises an injected field, check 4 strips the exempt shape it can and leaves the one it cannot, check 13 takes three of its eight sub-bullets and leaves the five that ask what happens elsewhere. There are more rejects than expects in the suite, which is the point: a sweep that over-reports costs more tokens than the check saves. Check 9 gained the direction that did not exist — a file on the feature's theme that no `docs[]` entry names, outside the source-of-truth net and drifting in silence |
| [v1.6.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.6.0) | checks 2, 5, 8, 11 and 12 were tagged `[human]`, never mechanized, and never listed under `REQUIRES A HUMAN PASS` — so they were not run and not printed, which is the one failure the script exists to prevent. A test now derives the list from the protocol and fails when a tagged check is missing from it. Check 15 gained its two pure-comparison halves: a `_profile.yml` whose `repo:` names another checkout, or whose `app:` does not govern the directory holding the spec — the spec folder copied between projects, every `cmd` in it now belonging to a different repo and every one of them still running |
| [v1.5.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.5.1) | every enum field is read lowercased. `status: Shipped` used to rank as unknown — which ranks as `draft` — so a shipped set audited as a draft: G1 clean and four checks skipped, with a root cause still asserted. A gate that fails open is worse than no gate |
| [v1.5.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.5.0) | shipping with a root cause still asserted is allowed **once, in writing, with an expiry date** — `defects[].accepted: { by, decided_on, until, because }`. Deciding to ship the trimmed scope and measure later is a real call; recording it in a log entry or an agent's memory is not, because neither can be checked against a date |
| [v1.4.2](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.4.2) | the `_log.md` entry is **opened before the work and completed after**, not appended at the end — the round that most needs a record is the one that never reaches the end. A delegated agent wrote four documents and hit a session limit before writing its entry; from outside it had produced nothing |
| [v1.4.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.4.1) | the `view` says which documents are **not due yet** rather than staying silent — a stage-1 set rendered as "1 docs" is indistinguishable from a set someone abandoned halfway, and correct is not the same as silent |
| [v1.4.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.4.0) | the set is written in **two stages** — `new` writes the registry and doc 01, `implement` writes docs 02 and 03 once the plan is confirmed. Those two are 71-83% of a set's prose and the only part rewritten whole when the plan moves, and a plan gets bounced two to four times before anyone commits to it. Plus `scripts/audit.py`: the protocol mechanized, because an agent runs the checks it *remembers* — twelve new checks, each shipped with the real failure that motivated it as a test |
| [v1.3.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.3.0) | `view` — a spec set rendered to one self-contained `view.html`: `basis:` as a chip on every claim with its evidence attached, each registry datum marked where it is cited in prose, the defect board with `depends_on` navigable, and the `evidence.md` gates on the front page. In markdown a guessed root cause and a measured one read identically; here they do not |
| [v1.2.1](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.2.1) | instrumentation removal is ordered after the last **run** that reads it, not after the last code phase — a `[MANUAL]` confirmation run comes later, and a spec that deletes its own oracle pushes the next step toward eyeballing pixels |
| [v1.2.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.2.0) | a gap-sweep kind for **adding** a check, not only removing one — an early return partitions its function and everything above it keeps running on the input the guard rejects; plus `verify` routing back through `review` when a refuted hypothesis moves the fix |
| [v1.1.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.1.0) | `_log.md` — the append-only handoff log, so a set worked by several models is reviewed against the file on disk rather than a stale context window |
| [v1.0.0](https://github.com/CesarRivasP/feature-spec/releases/tag/v1.0.0) | first public release — the registry, the four modes, the `basis:` contract, `_profile.yml`, intake, gap-sweep layers |

## License

MIT — see [LICENSE](LICENSE).
