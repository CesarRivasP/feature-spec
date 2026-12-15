# _facts.yml — SINGLE SOURCE OF TRUTH for feature <slug>
# Every datum that appears in >1 doc lives HERE and is copied verbatim into prose.
# Companion file: docs/features/_profile.yml — one per REPO, not per feature.
#   registry = what is true about this feature. profile = how this repo finds out.
#   Every `cmd` below is rendered from `_profile.yml commands.*`, never hand-typed.
# Editing a value here → run `feature-spec sync <slug>` to propagate.
# Auditing → `feature-spec audit <slug>` checks docs against this file.
# Reconciling with reality → `feature-spec verify <slug>` checks THIS FILE against
#   observations. audit proves the docs agree with the registry; only verify
#   proves the registry is true.
#
# THE SET IS WRITTEN IN TWO STAGES. `new` writes this file + doc 01 — the decision
#   surface, the part that gets bounced until someone says yes. `implement` writes
#   docs 02 and 03 — the build, ~75% of the set's prose, authored ONCE against a
#   plan that stopped moving. Which doc belongs to which stage is `docs[].stage`
#   at the bottom of this file.

feature: <slug>
profile: <path to the _profile.yml this set was written against>   # resolved by the upward walk
title: <Human-readable feature title>
status: draft           # draft | reviewed | implementing | shipped | paused
                        # ORDERED: draft < reviewed < implementing < shipped.
                        # `paused` holds the last real stage it reached.
                        # The ordering is what gates docs[].stage below:
                        #   draft     - the decision is still open. Registry + doc 01.
                        #   reviewed  - `review` ran, its findings are dispositioned in
                        #               _log.md, and the user confirmed. `implement` may
                        #               now write docs 02 and 03. The flip to `reviewed`
                        #               IS the record of that confirmation.
                        #   implementing / shipped - code exists or has landed.
                        # `shipped` is GATED: refused while any root_cause /
                        # contributing defect is still `basis: asserted`.
                        # See references/evidence.md §Gates (G1).
owners:
  technical: <who>
  external: <who / stakeholder>       # e.g. API partner, other team, automation owner

tracking:
  issues: []            # e.g. [303]
  pr: null              # e.g. 305
  milestone: null       # e.g. v1.4.2
  branch: null
  base_sha: null        # OPTIONAL, quoted: '3f2a1c9'. The commit the work started from. Check 48 lists
                        #   planned entries with commits after it (else after dates.drafted)
  shipped_in: null      # release tag once merged, e.g. hotfix/v1.4.1
  shipped_on: null      # publication date. `scripts/ship.py <dir> --tag <tag>` writes
  release_url: null     #   these three, flips status: and appends the revision
  rc_deltas: []         # OPTIONAL. Post-RC field adjustments (rc1..rcN) recorded by
                        #   commit/PR + reason without rewriting docs 02/03 line by line:
                        #   - { commit: '3f2a1c9', date: YYYY-MM-DD,
                        #       what: '...', because: '...' }
                        #   Never exempts G1 (asserted root causes still need evidence
                        #   or a live `accepted:` block with `until:`).
  blocked_by: null      # external owner + their clock, if any

dates:
  drafted: YYYY-MM-DD
  revisions:            # OLDEST FIRST — append at the end. Every doc's changelog runs
                        #   the other way (newest first), and that opposition is the
                        #   trap: the natural anchor for a new revision is the latest
                        #   tag, and prepending there is right in a doc and inverts
                        #   this list. Audit check 40 reads the order in both places,
                        #   and the date each changelog gives a tag against this one.
    - { tag: v2, date: YYYY-MM-DD, note: <what changed> }

# =====================================================================
# BASIS — every entry that CLAIMS SOMETHING ABOUT THE WORLD declares how
# it is known. Not optional. Full rules in references/evidence.md.
#
#   basis: measured   -> requires evidence: { how, cmd, date, value }
#   basis: asserted   -> requires falsified_by: <observation that kills it>
#   basis: decided    -> a choice, not a claim. No evidence needed.
#
# evidence.how: shell | git | device | log | provider-behavior
#   (cmd comes from _profile.yml commands.*)
#   shell  - a command. value = its output, verbatim.        <- commands.tests/lint/build
#   git    - repo/file state.                                <- commands.file_tracked/file_ignored
#   device - a NUMBERED manual procedure. value = observed.  <- commands.force_stop
#   log    - a log line. value = the decisive line, quoted.  <- commands.device_log
#   provider-behavior - what a third party ACTUALLY does. The strictest one:
#            `value` must be an observed HTTP response — status code and body —
#            never a description of the configuration. Real case: a claim about a
#            file-type filter was corrected TWICE, in opposite directions, first
#            understating the defence ("only validated client-side") and then
#            overstating it ("a tampered client cannot bypass it"). Both times the
#            error was reasoning about the provider's config instead of executing
#            the flow. A config is what you asked for; behavior is what you get.
#
# A MEASUREMENT IS A RUN, NOT A NUMBER. `value:` says what came back; it does not
# say how many times you looked, what varied while you looked, or whether the run
# happened at all. Full contract in references/evidence.md §A measurement is a run.
#
#   n: <int>        - runs behind this value. REQUIRED on how: device|log|sentry —
#                     how many times a person repeated a procedure is not
#                     recoverable from its output. `n: 1` is legitimate; a silent
#                     `n: 1` is how one run becomes a constant in a second set.
#   spread: '<range>' - the observed EXTREMES, verbatim: '0..308 fallas'. Required
#                     once n > 1. An average with no range is the shape this stops.
#   conditions: {}  - what you did NOT control and that varies. Which axes matter
#                     is per REPO, so the required keys live in
#                     `_profile.yml conditions_required:`. Real case: four events
#                     varying 2.3x in bitrate (3.47/6.76/8.01/8.20 Mbps) and not one
#                     number in either of two sets recorded which event it came from.
#                     Two entries linked by depends_on whose conditions disagree on
#                     a shared key is a CONTRADICTION: the comparison crossed a
#                     variable nobody held fixed.
#
#   A RUN WITHOUT ITS PRECONDITION PRODUCES NO DATUM. The confound was marked
#   BEFORE the run and the run happened anyway; it cost a retraction and a whole
#   device cycle. Record the attempt and nothing else — `basis:` stays `asserted`,
#   there is NO `value:`, and it is never reinterpreted afterwards:
#     evidence: { how: device, date: YYYY-MM-DD,
#                 outcome: aborted_no_conditions,
#                 aborted_because: 'the only event available was 720p; the claim
#                                   is about 1080p' }
#
#   ABSENCE OF SIGNAL IS NOT SIGNAL OF ABSENCE. A value recording that nothing was
#   found declares itself, names the path that WOULD have emitted, and states the
#   sampling. The check before "this does not happen in prod" is "does the path
#   emit?", never "is there a signature?".
#     evidence: { how: log, cmd: '<query>', date: YYYY-MM-DD,
#                 value: '0 events matching player.error in 30d',
#                 absence: true,
#                 emits: 'usePlayerActions.js:399 onError -> Sentry',  # null = nothing
#                 sample_rate: 0.2 }    # at 0.2, 4 of 5 occurrences never appear
#   `absence: false` says the opposite on purpose: a value that READS like an empty
#   result ("foco final: tile 2 — 0 events de focus perdido") but is an observation.
#   Check 33's heuristic is a regex over prose; the declaration outranks it.
#
# This is NOT only for numbers. Behavioral claims ("the framework focuses the
# first item") and file/git-state claims ("not committed yet") are claims too.
# They get basis: measured/how: device|git, or basis: asserted.
# There is no third option and no exemption for "obvious".
#
# A `cmd` that derives scope names ONE symbol — no regex alternation.
# `rg 'A|B'` fuses two result sets and misattributes members between them.
# =====================================================================
# example (cmd is _profile.yml commands.tests; value must contain tests_expect):
#   tests_baseline:
#     basis: measured
#     evidence: { how: shell, cmd: "<commands.tests>",
#                 date: 2026-08-03, value: "280/280 passing (28 files)" }
#
# example of a run someone performed, with its bar and its conditions:
#   degradation_threshold_tiles:
#     basis: measured
#     evidence: { how: device, cmd: "<the numbered procedure>", date: 2026-09-15,
#                 value: 3, n: 5, spread: "0..308 fallas",
#                 conditions: { stream_bitrate_bps: 8200000, resolution: 1920x1080,
#                               build: production-release-1.4.3 } }
#
# example of a conclusion READ OFF measurements already here (check 35) — no how,
# no cmd, and no n/spread: it inherits its sources' bar. `measured` only while every
# source is measured and not retracted:
#   cpu_is_the_ceiling:
#     basis: measured
#     evidence: { derived_from: [limits.frames_single_url, limits.frames_multi_url],
#                 date: 2026-09-23, value: '32,1 vs 50,3 fps with the same levers' }
#
# An entry that turned out WRONG is never deleted and never silently edited
# (check 36). Written BESIDE the original, which stays:
#   retracted_on: YYYY-MM-DD           # no longer holds
#   retracted_by: limits.<replacement> #   or retracted_because: '<why>'
#   corrected_on: YYYY-MM-DD           # holds, amended
#   corrected_by: limits.<evidence>    #   optional
#   correction: '<what changed, one sentence a citing set can quote>'

# --- decisions taken about this feature ---
# A decision is not a datum with a value to grep — it is a PREMISE that prose hangs
# off. `sync` propagates data; nothing follows a premise when it changes, so the
# prose keeps promising what was cancelled. Give each one a key and cite the key.
decisions: {}           # e.g. { scope_trimmed: { date: YYYY-MM-DD, basis: decided,
                        #          what: 'deferred the durable table; peak is 200x below
                        #                 the threshold that motivated it',
                        #          cited_in: ['01 §2.4', '02 Fase 5', '03 §3.1'] } }
                        #
                        # untested_because: '<reason>' — OPTIONAL. A decision dated after
                        #   the tests doc's `regenerated_on:` that the doc never names is a
                        #   check 49 candidate; this says once that it needs no test.
                        #
                        # `cited_in:` lists the sections that REST on this decision.
                        # Changing the decision means walking that list — `sync` cannot,
                        # because it replaces values and a premise has no value to
                        # replace. Real case: a cancelled heartbeat left 14 places in
                        # prose still promising it, including a complete step in doc 03
                        # telling an operator to create a monitor that was already
                        # cancelled. Doc 03 is the one handed to a person to execute; an
                        # obsolete instruction there is not cosmetic drift, it is work
                        # done wrong.
                        # And the second-order case: one decision's death can orphan
                        # ANOTHER decision's justification. A table's deferral was
                        # justified with "for alerting we don't need it, the Crons
                        # monitor covers the absence". When the monitor was cancelled the
                        # table stayed deferred — but no longer for the written reason.
                        #
                        # revised_on: YYYY-MM-DD — set this when you edit `what:` on an
                        # EXISTING key instead of minting a new one. A decision has no
                        # `status: dead` to cascade from the way a defect does; this date
                        # is the only signal that the premise moved. Pairs with `changes[]
                        # depends_on:` below — audit check 34 reads it.

# --- domain facts (fill with the real shared numbers/names) ---
limits: {}              # e.g. { cloudflare: { timeout_s: 100, error: 524 } }

entorno: {}             # OPTIONAL. Facts about the environment this feature must run
                        # INSIDE and does not control: OS versions of the target
                        # machines, the third-party ERP's version, the state of an
                        # account the client is still opening, the manual process
                        # being replaced. Leave `{}` when the target is infrastructure
                        # you own — then this belongs in the profile, not here.
                        #
                        #   These are claims about the world, so each entry declares
                        #   `basis:` like anything else, and an entry sourced from what
                        #   a client SAID in a meeting is `asserted`, never `measured` —
                        #   `falsified_by:` names the command that would settle it.
                        #   e.g. { so_estaciones: { valor: 'Windows 11', basis: asserted,
                        #          falsified_by: '`winver` on each machine' } }
                        #
                        #   Kept separate from `limits:` on purpose: a limit is a number
                        #   the feature must respect, an environment fact is a condition
                        #   that can turn out false and invalidate a decision. When one
                        #   does, it is `alternatives[] falsified_by` that fires.

# Scope is TWO disjoint lists — do not mix them:
changes: []             # components CREATED or MODIFIED by this feature (bots, edge functions, modules).
                        #   ONLY these participate in scope-parity (audit check 7).
                        #
                        #   Every entry carries TWO orthogonal fields. The template used to
                        #   assume each change simply gets built; in practice three other
                        #   states exist, and a session that has to invent them invents them
                        #   differently each time — the exact drift this registry prevents.
                        #
                        #   kind: (lifecycle)  planned | deferred | moved_out | pending
                        #     planned    - will be built by this set. The default.
                        #     deferred   - written, decided NOT to apply now. REQUIRES
                        #                  `deferred_because:` (a decisions.* key) and
                        #                  `reopens_when:`. A deferral with no reopen
                        #                  condition is not deferred — it is abandoned
                        #                  with better wording.
                        #     moved_out  - left for another set or issue. REQUIRES `moved_to:`.
                        #     pending    - adopted from another set, not applied here yet.
                        #                  REQUIRES `transferred_from:`.
                        #   where: (location)  repo | external
                        #     repo       - `file:` is a path in this checkout. The default.
                        #     external   - the change is real but has no file here (a cron
                        #                  job, a dashboard setting, a provider config).
                        #                  Audit does not try to resolve `file:` on disk.
                        #
                        #   `implement` REFUSES to run while any entry has no `kind:` —
                        #   an unclassified change is an undecided one, and doc 02 would
                        #   be written against a scope nobody settled.
                        #   - { id: C1, file: src/x.ts, kind: planned, change: '...' }
                        #   - { id: C2, file: src/y.ts, kind: deferred, change: '...',
                        #       deferred_because: decisions.scope_trimmed,
                        #       reopens_when: 'daily peak passes ~200 distinct users. Today: 5' }
                        #   - { id: C6, file: src/z.ts, kind: moved_out, moved_to: 'issue #28 — 2026-08-28' }
                        #   - { id: C7, file: 'cron.job jobid 1', kind: planned, where: external }
                        #
                        #   A `file:` under `kind: planned, where: repo` that does not exist on
                        #   disk is only a finding once `status:` reaches `implementing` — before
                        #   that, a file this set is going to create legitimately isn't there yet.
                        #
                        #   OPTIONAL, any `kind:` — an entry whose `file:`/`change:` rests on a
                        #   `decisions.*` premise, not just a `deferred` one, may declare it:
                        #     depends_on: [decisions.<key>]   # which premise this rests on
                        #     reviewed_on: YYYY-MM-DD         # last time a human confirmed it
                        #                                     #   still holds against that premise
                        #   Real case: an entry kept pointing at a directory a later decision had
                        #   retired. Nothing connected the two — the decision's `what:` was simply
                        #   edited — so the stale entry rode through `implement` unchallenged.
                        #   Audit check 34: `depends_on` names a decision carrying `revised_on:`
                        #   newer than this entry's `reviewed_on:` (or missing it) → DRIFT.
                        #   - { id: C16, file: functions/export/handler.ts, kind: planned,
                        #       change: '...', depends_on: [decisions.export_location],
                        #       reviewed_on: 2026-09-12 }
                        #   `depends_on:` may also name a hypothesis — `[defects.D1]` —
                        #   for an entry deferred or shaped BECAUSE something is unproven.
                        #   When D1 goes `dead`, `fixed` or `basis: measured` after this
                        #   entry's `reviewed_on:`, check 34 says so: a deferral waiting
                        #   on an answer may have just become permanent, or due.
                        #
                        #   built_on: YYYY-MM-DD — the day it landed. `kind:` is INTENT
                        #   and says nothing about whether the thing exists. Required on
                        #   every `kind: planned` entry by the time the set is `shipped`
                        #   (check 39). Real case: after thirty rounds a registry could
                        #   not answer "what is done?"; its author invented `built:`,
                        #   missed it on two entries, and a report counted 18 components
                        #   where there were 20. `built_in: R35` beside it if the round
                        #   matters. A `built_on:` while `status:` is below
                        #   `implementing` is a set that forgot to flip.
                        #
                        #   fixes: [D1, D4] — OPTIONAL, the `defects[]` this change is
                        #   the fix for. Once every change naming a defect here carries
                        #   `built_on:` and the defect is still `status: open` with no
                        #   `outcome:`, check 47 says so (DRIFT): the fix landed and the
                        #   registry still calls the bug open. Real case: fourteen
                        #   defects stayed open after their fixes merged and surfaced
                        #   only at ship time, as fourteen of 23 blockers at once.

source_tree:            # OPTIONAL until `implementing`, then expected. The part of the
                        #   tree this set OWNS, as positive globs, so check 38 can compare
                        #   the disk against `changes[]` — the direction nothing else
                        #   compares. Real case: ten components built, tested and deployed
                        #   had no `changes[]` entry for fifteen rounds, and every audit
                        #   in between came back clean.
                        #   A file here that no `changes[].file` names (or sits under, when
                        #   `file:` is a directory) → DRIFT. Every exclusion says why.
                        #   e.g. { globs: ['src/**/*.ts', 'src/**/*.tsx'],
                        #          exclude: [ { glob: '**/*.test.ts',
                        #                       because: 'tests are counted by tests_baseline' },
                        #                     { glob: 'src/assets/seg/*.ts',
                        #                       because: 'generated by pipeline/manifest.ts' } ] }
related_docs: []        # docs/guides REFERENCED but NOT modified (e.g. manual-user-creation.md).
                        #   context pointers only — never scope-parity members.
                        #   A related_doc's STATE is a claim: "sin commitear" needs
                        #   basis: measured / how: git. NEVER copy it from a sibling spec.
                        #   - { file: x.md, tracked: false, basis: measured,
                        #       evidence: { how: git, cmd: "<commands.file_tracked> x.md",
                        #                   date: YYYY-MM-DD,
                        #                   value: "error: pathspec 'x.md' did not match any file(s)" } }

# --- defects / hypotheses under investigation ---
defects: []
  # `status:` is exactly one of open | fixed | dead. A hypothesis REFUTED is `dead`.
  # One CONFIRMED is `basis: measured` and stays `open` until its fix lands, then
  # `fixed`. Any other word — `resolved`, `closed`, `confirmed` — is read by no rule:
  # the cascade (check 27) and check 34 follow `dead` / `fixed` / `measured` only.
  # Real case: six defects closed as `resolved`, two of them false, one with a whole
  # component deferred on it — and nothing that depended on them was revisited.
  # - id: D3
  #   role: root_cause        # root_cause | contributing | symptom | cosmetic
  #   claim: 'row 0 never mounts because _initialRenderRegion clamps'
  #   basis: asserted         # asserted until a device/log run confirms it
  #   falsified_by: 'a log line proving row 0 DID mount while focus still died'
  #   log_line: '<TAG>.mount id=<uid> row=0' # emitter that produces it; null = must be built
  #   status: open            # open | fixed | dead
  #   # An entry that STAYS open needs to say why, or a cold reader — and audit —
  #   # reads it as unfinished work this set forgot about:
  #   outcome: null           # the answer this entry now has. Required once a
  #                           #   depends_on target dies or changes basis: the
  #                           #   question got answered elsewhere and nobody came
  #                           #   back. Staying `open` as an accepted risk is
  #                           #   valid; staying open with no `outcome:` is not.
  #   owned_by: null          # where the fix lives, if it is not this set. A defect
  #                           #   this set FOUND but another set FIXES stays `open`
  #                           #   on purpose — closing it would be a lie — but
  #                           #   without this field it reads as pending work here.
  #   note_ownership: null    # why it is still open in THIS set
  #
  #   # SHIPPING WITH THIS STILL ASSERTED, ON PURPOSE. Gate G1 refuses `shipped`
  #   # while a root_cause/contributing defect is `basis: asserted` — and that is
  #   # right, but there is a legitimate case it had no room for: the team knows
  #   # the cause is unproven, ships the trimmed scope anyway, and schedules the
  #   # measurement. Without a field for it, that decision goes into a log entry
  #   # or an agent's memory, and NEITHER is read by the audit, the next agent, or
  #   # the view. From outside, "we looked and chose to wait" is indistinguishable
  #   # from "nobody looked".
  #   #
  #   # This is a DEFERRAL WITH A DEADLINE, not an exemption. Same rule the
  #   # registry already applies to `changes[]`: a postponement with no reopen
  #   # condition is abandonment with better wording. All four fields required.
  #   accepted:
  #     by: <a person>        # never an agent. An agent cannot accept a risk on
  #                           #   its own behalf; the audit rejects a model id here.
  #     decided_on: YYYY-MM-DD
  #     until: YYYY-MM-DD     # the date the measurement is due. It EXPIRES: past
  #                           #   this, G1 refuses `shipped` again and names the
  #                           #   date. That expiry is the whole point — it is
  #                           #   what a memory or a log entry cannot do.
  #     because: 'ships the trimmed scope; the >1000-object run needs production
  #               volume that does not exist yet'
  #   # (never name a date field `on:` — YAML 1.1 reads it as the boolean True)
  #   # once measured:
  #   #   basis: measured
  #   #   evidence: { how: log, cmd: "<commands.device_log>", date: YYYY-MM-DD,
  #   #               value: '<TAG>.mount id=listA row=0' }

# --- fix alternatives considered ---
alternatives: []
  # - id: A2
  #   name: suppress-when-invalid
  #   outcome: discarded      # chosen | discarded | reopened
  #   because: 'clamping to the last valid index is enough'
  #   basis: asserted         # asserted = discarded by REASONING, not measurement
  #   depends_on: [D3]        # registry ids this rationale rests on.
  #                           #   If any dies, `verify` REOPENS this entry.
  #   falsified_by: 'evidence that any index > 0 rearms the deferred scroll'

worst_case: {}          # e.g. { case: nueva-manera, chars: 24000, gen_s: 150 }

# --- HTTP / interface contracts (prose JSON blocks must match these) ---
contracts:
  # request_body: [field_a, field_b, ...]
  # response_ok:  { field: type }
  # response_err: { field: type }
  # validated_in: src/x/validate.ts   # OPTIONAL — the code that checks this payload
  #                                   #   at runtime. Check 43 greps it for every field
  #                                   #   and lists the ones it never names. The
  #                                   #   durable bridge is a contract parity TEST
  #                                   #   (references/implementable.md §Contract parity);
  #                                   #   this field is how the audit finds a missing one.

endpoints: {}           # e.g. { edge_proxy: chat-result, external_get: /webhook/chat-result }
env_vars: []            # names only, never values. e.g. [RESULT_URL, RESULT_TOKEN]

# --- verification anchors ---
# tests_baseline is MEASURED — use the basis/evidence shape, never a hand-typed string.
tests_baseline:
  basis: measured
  evidence: { how: shell, cmd: "<test runner cmd>", date: "<YYYY-MM-DD>",
              value: "<n/n passing (m files)>" }
reserved_ids: {}        # OPTIONAL. Ids that must never be handed out again, with why.
                        #   A retired criterion stays in `acceptance[]` (status: retired),
                        #   so reusing its id is already a duplicate — check 37. This is
                        #   for ids DELETED before that existed, which left nothing to
                        #   collide with. Real case: AC21/AC22 removed in R5 with a
                        #   decision saying they return verbatim if it reopens; in R21
                        #   the same ids went to two new criteria.
                        #   e.g. { AC21: 'removed R5 with C15/C16; returns verbatim if
                        #          decisions.typesafe_judgment_layer reopens' }
acceptance: []          # Definition-of-Done items (shared across docs).
                        #   Authored by `new`, in STAGE 1: "what would make this done" is an
                        #   INPUT to deciding whether to build it, not an output of building.
                        #   Only its rendering as doc 02e's Definition of Done waits for
                        #   `implement`. Until then this list is the only home the criteria
                        #   have — which is why they carry their own state rather than
                        #   depending on a doc that does not exist yet.
                        #
                        #   EACH CRITERION CARRIES ITS OWN STATE. A plain string is still
                        #   accepted and reads as `status: written`, so existing sets do not
                        #   break — but a set cannot reach `shipped` on strings alone.
                        #     status: written  - the criterion exists. Nothing was run.
                        #     status: executed - it was run. Record when, and what happened.
                        #     status: approved - it was run AND it passed.
                        #     status: retired  - no longer reachable or relevant. Does not
                        #                        block `shipped`; kept, never deleted, so
                        #                        its citations still resolve. Requires
                        #                        retired_on: YYYY-MM-DD + retired_because:
                        #   - { id: AC1, item: 'el cron deja rastro de cada corrida',
                        #       status: approved, verified_on: YYYY-MM-DD,
                        #       evidence: 'la corrida de las 06:00 quedó registrada' }
                        #   - id: AC23
                        #     item: 'la grilla abre con 4 tiles en vivo'
                        #     status: written            # written | executed | approved | retired
                        #     closes: D1                 # optional: defect id whose accepted risk this settles
                        #     attempts:                  # optional, append-only, oldest first (`facts.py add-attempt`)
                        #       - date: YYYY-MM-DD
                        #         round: R<n>              # optional: the round that ran it
                        #         outcome: aborted_no_conditions   # aborted_no_conditions | failed | passed
                        #         aborted_because: 'no live event available in the window'
                        #         env: 'production-release-1.4.3, Fire TV Cube'
                        #         note: '...'              # optional free text
                        #
                        #   A `[MANUAL]` step in doc 02 records its run HERE, on the
                        #   criterion it verifies — `status: executed`, `verified_on:`,
                        #   and what was observed in `evidence:`. Not in a paragraph
                        #   under the step: there, a manual step that ran and one that
                        #   did not are indistinguishable to anything but a reader.
                        #
                        #   Why the field exists: an E2E step was executed and approved and
                        #   the fact lived ONLY in prose inside a log entry. Later entries
                        #   kept saying it was pending. Nobody lied — there was nowhere to
                        #   write it, and the log is append-only, so the last mention wins
                        #   even when it is the oldest.
                        #
                        #   And the harder case it exists to stop: a set was marked `shipped`
                        #   holding two criteria that NOTHING could satisfy, one of them
                        #   annotated "this is THE test of the set". The decision that killed
                        #   them was recorded correctly in _log.md — but the log is narrative
                        #   and acceptance[] is contract. The audit passed clean because no
                        #   check compared acceptance[] against reality. Now one does.


# --- cross-doc registry ---
# List the docs in this set so audit knows what to check and cross-refs can resolve.
#
# `stage:` is the `status:` this doc is written AT. A doc whose stage the set has
# not reached is NOT expected on disk, and audit skips the checks that read it
# (5 checklist coverage, 6 acceptance parity, 13 doc-02 executability) instead of
# reporting a pile of DRIFT against a file nobody was supposed to write yet.
# Stage reached and the file is missing → that IS a finding.
#
# A doc with no `stage:` is read as `draft`. Sets written before staging keep
# auditing exactly as they did.
#
# `regenerated_on: YYYY-MM-DD` — the day this doc was last rewritten against the
# registry. `sync` moves values; a sentence that stopped being true has no value to
# move. Check 42 lists every entry the doc cites that moved after this date —
# built, measured, revised, retired. Real case: the doc handed to an external
# reviewer went 31 rounds untouched and carried five false claims, one contradicting a
# measurement in its own registry. Bump it when you reread the doc, not only when
# you rewrite it.
#
# `role:` — master-plan | implementation | tests | stakeholder, the four the set
# writes; `legacy` for a doc written BEFORE the set that it now absorbs; `derived`
# for one generated FROM it — a PR body, release notes, a runbook. Check 9 wants
# every sibling named here; `sync` never writes into `legacy` or `derived`, and
# `view` renders them as context. `pr-body.md` registered as `legacy` was false.
#
# Never add an `exists:` field here. File presence is cheap to verify, so it is
# read from disk — asserting it is the same defect as copying a test count.
docs:
  - { id: "01", file: 01-master-plan.md, role: master-plan, stage: draft }
  - { id: "02", file: 02-implementation.md, role: implementation, stage: reviewed }
  - { id: "02e", file: 02e-tests-and-e2e.md, role: tests, stage: reviewed }
  - { id: "03", file: 03-stakeholder-requirements.md, role: stakeholder, stage: reviewed }
