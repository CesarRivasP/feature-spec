# `review <slug>` — gap sweep (is this safe to build?)
Runs `references/gap-sweep.md` against an existing spec set, **plus one `references/gap-sweep-<layer>.md` per entry in `_profile.yml gap_sweep_layers:`**. The base file holds the kinds of change every codebase has; the layers hold what a stack can break that no other stack can (exported components and Doze on Android, RLS and webhook replay on a BaaS, dead D-pad focus on TV). A stack with no layer yet is a **stated blind spot** in the output, not a clean pass — write the layer, it's ~40 lines. Complements `audit`, does not replace it:

| | asks | catches |
|---|---|---|
| `audit` | do the docs agree with the registry? | contradictions, drift, orphan facts |
| `review` | if built literally, what breaks? | unhandled rate limits, open endpoints, non-idempotent writes, PII, silent fallbacks, dead-end rescue flows |

Output: findings tagged `FUNCTIONAL` / `SECURITY`, each with a concrete failure scenario (inputs/state → wrong behavior). No scenario → not a finding. Fixes land in `_facts.yml` first, then `sync`; accepted risks land in doc 01 §Riesgos with a reason.

Run it after `new`, and again whenever `changes[]` grows.

**Optional pre-gate (Gemini Decision 2).** When `google-genai` (with Decisions API support) and `GEMINI_API_KEY` are available locally, `python3 scripts/gap_prescan.py docs/features/<slug>/` sends `_facts.yml` + in-scope docs once as a shared input and scores base gap-sweep risks, cross-doc prose contradictions, `acceptance[]` coverage, and Doc 02 executability in parallel — flagging items above `--threshold` (`0.6`) so the generative sweep focuses on concrete failure scenarios and fixes. If not installed or unconfigured, it prints a 1-line notice and exits `0`, leaving the conventional `review` flow unchanged. **Free Tier privacy:** do not send confidential, client, or NDA-bound specs on Google AI Studio's Free Tier (Google may use Free Tier inputs to improve products).

**In parallel, when the profile opts in** (`_profile.yml parallel.review_layers: true`, `references/parallel.md`). The base sweep and each layer read the same registry and none reads another's output, so they run at once: the base sweep and the scale question in tier `strong`, each layer in tier `mid`. Before starting any, open the log stub naming every subagent, its tier and the model it resolved to. Each gets a brief from disk — spec dir, profile, its one checklist file, the registry spans from `audit.py <dir> --index` — and returns findings in the shape `parallel.md` gives; none writes a file. Merge in the main session: drop lines with no scenario, dedupe by entry and scenario, tag each finding with the file that raised it. Dispositions stay in the main session. With no `parallel:` key, or no way to start a subagent, it runs serially and the log says so.

It also asks the question that is not about safety at all: **is this worth building now, at this scale?** For every `changes[]` entry answering a limit of scale — the real measured value today, the threshold, and the distance between them. Orders of magnitude apart makes the entry a candidate for `kind: deferred` with its `reopens_when:`. *Real case:* the measurement showed the fix was ~200x ahead of the need; the set was cut in half and what remained was observability, not scalability. **The measurement is mandatory** — without the number it is one opinion against another.

**`review` is the gate between stage 1 and stage 2.** Its findings are dispositioned, the user confirms, `status:` flips to `reviewed`, and only then does `implement` write docs 02 and 03. Running it while doc 02 does not exist yet is the point, not a limitation: a finding that lands in `changes[]` here costs a registry edit, and the same finding after 02 exists costs the phase that was written around it.

---

Every mode starts by reading `_log.md` from disk and opens its own entry before editing (`SKILL.md` §Modes, `references/handoff.md`). The rules every mode that writes is held to: `references/rules.md`.
