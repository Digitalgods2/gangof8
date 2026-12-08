# Gang of 8

![Gang of 8](gangof8/static/gangof8-text.png)

Gang of 8 is a local, auditable coordinator for multiple LLMs. It can
convene the whole configured council to compare independent solutions, or turn
the same council into a build team whose members own different parts of a
larger job. The application runs the models, captures their work as real
artifacts, verifies it, and keeps an audit trail. Manual mode requires approval
before moving finished work into a real project; per-run **God mode** provides
advance consent for in-contract actions without disabling validation, budgets,
deadlines, cancellation, or scope boundaries.

The name describes the intended full roster: one coordinator plus seven model
seats. The bundled roster can combine three local CLI seats (Claude, Codex, and
Gemini, which runs on Google's Antigravity CLI) with four optional OpenRouter
seats (DeepSeek, GLM, Qwen, and Kimi).
Seats can be enabled, disabled, remapped, and model-pinned in Settings. The
dashboard header also exposes all seven brands as immediate checkboxes, so the
working roster can be changed without opening Settings. New runs snapshot the
enabled roster; disabling seats is the supported way to use a smaller council.

The repository ships a versioned portable settings profile. A fresh
installation uses it when no `settings.json` exists, and any installation can
export its current profile, import another one, or restore the packaged profile
from Settings. Profiles move council/model choices and preferences only; they
never contain API keys, workspaces, sandbox paths, or session data.

Gang of 8 is currently version `0.1.0` and under active development. It is a
single-user desktop service, not a hosted multi-tenant system.

## Execution and recovery invariants

The same task-neutral controller rules apply to programs, documents, research,
PDFs, data, designs, and every other deliverable:

1. The Outcome Contract and stable R-number acceptance criteria are frozen once
   and shared by authors, validators, reviewers, and enforcement.
2. In Full Council mode, every healthy enabled seat participates once against
   the real owner baseline. One accountable owner integrates final bytes. A
   repair reuses completed participation instead of replaying all seven seats.
3. Source writes, staging, installs, builds, validators, and release run in a
   coordinator-owned dependency order even when a model lists them differently.
4. Objective gates and AI review are separate. Hashes, commands, strict format
   parsing, searchable text, PDF structure, runtime behavior, and release-byte
   equality can block release. A malformed or unavailable reviewer cannot
   invalidate bytes that passed those gates. Checks that code can decide are
   not left to a reviewer's eye: a PDF's alphabetical index must be in order,
   and when a contract names the five mother sauces, they must appear in the
   order the contract names them.
5. Verified artifacts are immutable content-addressed checkpoints under
   `data/blobs/sha256/`. Repairs branch from the active checkpoint and replace
   it only after a new candidate passes objective validation.
6. Every physical provider dispatch reserves one goal-budget slot before it
   starts. Timeouts, transport failures, and reasoning-only responses still
   consume that slot. Parallel fan-out therefore cannot overshoot the cap.
7. Recovery observes the first causal failure, chooses a changed bounded
   action, repairs the narrowest producer, reruns downstream gates, records the
   evidence, and stops on success, exhaustion, cancellation, budget, deadline,
   or no progress. The repairing owner receives the causal error (not just the
   downstream symptom) and the exact failed producer as an unverified repair
   baseline, so it fixes the cause instead of rewriting from scratch.
8. Restart resumes durable package phase evidence and completed council reports.
   It does not deliberately turn a reviewer error into a fresh full-council
   production run.

The dashboard shows two explicit lanes—**Objective verification** and **AI
review**—plus the active checkpoint, controller phase, defect evidence, repair
state, and model attempts by seat.

Session completion and goal delivery are deliberately separate. A council turn
may finish successfully while its package is still building, validating, or
recovering. The dashboard uses “goal finished successfully” only after the
verified release transaction completes; otherwise it names the parent goal's
live, paused, failed, or reconciliation state.

## The two collaboration shapes

Ordinary requests and planned builds use the same contract, budget, checkpoint,
verification, and recovery logic. They differ only in collaboration shape.

| | Ordinary task | Build-team goal |
|---|---|---|
| Start it with | Any normal prompt | `/goal <objective>`, or a substantial build brief auto-routed from `/tasks` |
| Best for | Questions, research, reviews, designs, and bounded deliverables | Multi-file builds, overhauls, and long objectives |
| Council behavior | Routed: one lead with specialists on demand, a full panel of independent takes, or a blind best-of-N tournament | The architect creates owned work packages with dependencies, plus parallel research packages for content-heavy goals |
| Model ownership | Competing whole solutions, followed by blind selection | One named model atomically authors each cohesive package; models run in parallel across packages |
| Concurrency | Panel calls, smoke checks, and judge waves run in parallel | Descriptive contract work may overlap; runtime consumers wait for accepted provider bytes |
| Integration | Blind best-of-N plus a strong finishing/chair pass | A hard-after QA owner inspects actual staging before deterministic assembly |
| Delivery | A governed `promote` action for the session | Browser/semantic acceptance, then one hash-bound diff and approval |

### Choosing the route

A router reads each request and picks the smallest shape that fits, explaining
its choice before the run starts. The composer's **Execution** selector offers
`Auto`, `Focused` and `Planned build`; a **Show costlier modes** checkbox reveals the two
comparison routes, `Council` and `Best-of-all`.

They sit behind an opt-in because they cost a multiple of the others: every
enabled seat writes a complete answer and all but one is discarded, so spend
scales with the seat count. That is worth paying when you want competing whole
answers to choose between, and wasteful when you want one thing built. Nothing
is removed — both routes stay fully available to anyone who ticks the box, and
to the API.

### One model does, another checks

Whichever route runs, **a seat that did not author the result reads it before
delivery** — the file for a build, the composed answer for a question. This is a
floor, not a routing profile and not a setting you have to find: a single-model
run still gets a second pair of eyes. Every seat whose text is in the file or
answer counts as an author. If no other seat is enabled, or none gives a verdict,
the result says it was not checked and cannot claim high confidence.

A FAIL must be **confirmed by a second, different seat** before it can refuse
delivery, so one reviewer's bad call cannot veto a good build, while a confirmed
FAIL is not commentary. See `GANGOF8_REVIEW`, `GANGOF8_REVIEW_CONFIRM` and
`GANGOF8_REVIEW_BLOCKS`.

A run counts as `succeeded` only when its result is complete. Tests that ran and
still fail stop delivery (`failed_verification`), a leftover fragment is
`partial`, and a run where no model answered is `failed`.

### What a run costs

Every model call is recorded in `data/usage.db` with the tokens and cost the
provider reported: runs, builds, Enhance, Auto routing and web search, failed calls
included. The composer shows today's total, each run shows its own, and
`GET /usage` returns both. No prompt text is stored there, and the totals stay when
you delete a session.

- OpenRouter reports the amount billed.
- The Claude CLI reports the API list price, even when a subscription covers it.
- Codex, Antigravity and the Gemini API key report tokens but no price.

Run limits count model calls, not money. The time limit is checked between rounds,
so it does not stop a run that finishes in one round.

### Long attachments

Models are given the first 20,000 characters of an attached text file. The rest
is split into files they can read during the run. The composer says so when you
attach the file, and the result lists any part that nobody read.

### Research provenance

`web_search` is Google Search grounding through the Gemini SDK, so it needs a
Gemini API key. **Without one it is enabled, permitted to every seat, and
inert** — the models answer from their own recall instead.

That is a legitimate result, but it is not the same claim as researched content,
so a run that asked for research and performed no lookup now says so in its
result: what the reason was, and that the output is unverified against sources.
Add the key in **Settings → API keys** to make research real.

This distinction preserves the reason for using several models. A tournament
is useful when several independent answers improve selection. A build team is
useful when seven models should contribute seven different pieces instead of
rewriting the same file seven times.

### Routing at a glance

```mermaid
flowchart TD
    Start(["User submits a task"]) --> Classify{{"Coordinator classifies"}}
    Classify -->|"Question or design task"| Ordinary["Ordinary task: panel"]
    Classify -->|"/goal or auto-routed"| Goal["Build-team goal: owners"]
    Ordinary --> OrdinaryWhat["Every seat competes"]
    Goal --> GoalWhat["Owned package graph"]
    OrdinaryWhat --> OrdinaryPick["Judges pick the winner"]
    GoalWhat --> GoalPick["Owners build in parallel"]
    OrdinaryPick --> OrdinaryDeliver["'promote' approval"]
    GoalPick --> GoalDeliver["'promote_batch' approval"]
```

Substantial production briefs no longer depend on the user remembering the
`/goal` command. The dashboard and `POST /tasks` conservatively recognize long,
multi-surface implementation requests and return a goal response with
`auto_routed: true`. Short fixes, questions, attachment-driven work, and bounded
deliverables remain ordinary sessions.

Attached source code is classified from the user's directive, not from
incidental method names inside the attachment. Requests to fix, improve, or
return an attached implementation therefore enter the code workflow and its
authoring policy; genuine destructive directives remain governed actions.

### Outcome contracts and execution profiles

The dashboard performs a bounded preflight before convening the council. It
turns the prompt into an editable **Outcome Contract**: the intended outcome,
concrete deliverables, acceptance criteria, constraints, exclusions, paths,
task class, risk, and bounded budget. With JEV enabled, Auto routing may add one
typed decision call; the result is cached for submission. Confirm or edit the
contract before starting. The same versioned contract then follows every
prompt, build-team package, verifier, repair pass, and final release.

For Planned builds, that preflight also shows the concrete package graph,
package owners and participation modes, expected model calls, the hard call
ceiling, and the gates that must pass before delivery. Portfolio audits are
deterministically decomposed at preview time, so their cost shape is visible
before any council model is convened.

Preflight also explains its route recommendation. The selector always remains
under human control:

| Profile | Behavior |
|---|---|
| `Auto` | Scores the eligible routes from task type, complexity, risk, build shape, and sufficiently sampled past evaluations |
| `Focused` | One lead owns the result and calls specialist roles only as needed |
| `Council` | Convenes every enabled seat (or your explicit Settings panel roster) for independent takes and synthesis. Costs up to one call per seat per round |
| `Best-of-all` | Every enabled model attempts one complete single-artifact candidate; runnable candidates are validated, judged blindly, and the strongest is selected |
| `Planned build` | Plans owned packages, runs independent packages in parallel when decomposition permits, then verifies one final-batch release |

A substantial brief is auto-routed to Planned build when it names an action
(build, write, create, compile, produce, generate, assemble, ...), a delivered
file (software, or a document such as PDF, DOCX, XLSX, PPTX, EPUB), and a
measurable quantity. "Compile a searchable PDF of 100 recipes" routes; "make me
a PDF about sauces" stays focused.

An explicit profile is never overridden by adaptive routing. Auto-routing
stores its candidate scores, filters, reason, policy version, and historical
evidence on the session or goal so the decision remains inspectable.

Every session detail view also contains an **Artifact Workbench**. Candidate,
verified, and delivered files are listed with hashes, preview and download
controls, and their latest approval diff. Text is bounded, raster images are
served directly, and generated HTML runs only inside a sandboxed iframe with a
restrictive content-security policy.

While a run is active, safe steering controls can add a durable constraint,
change the focus, increase bounded calls/rounds/time, or request composition
after the current step. One-shot commands are claimed atomically by the worker;
the API never edits a live in-memory session from another thread. Completed
runs can be rated, copied into the composer, or saved as portable playbooks.
Playbooks preserve intent and contract but remove machine-specific source and
delivery roots, approvals, leases, artifacts, and attachment bodies.

For file-producing code, content, design, and explicit revision tasks, prose is
never accepted as proof of completion. Success requires an executed file write,
edit, or delivery action followed by artifact verification. If the owner fails
or every model returns a stub, the run terminates as `failed_verification` with
low confidence before a summarizer can claim that a missing file was delivered.
External actions such as send, delete, and deploy continue through their own
governance ledger rather than pretending to be file deliverables.

## Frontier implementation policy

Claude and Codex are treated as implementation capacity first and evaluation
capacity second when they are enabled:

- a planned build gives one accountable owner the cohesive package baseline;
  every other enabled frontier/resource seat receives a distinct useful lens
  against those real bytes rather than an artificial extra package;
- an ordinary code tournament requires a candidate from every enabled frontier
  author, and each required candidate must pass the runtime gate;
- a failed frontier candidate goes back to the same model for implementation
  repair before judging; returning later only as a judge does not satisfy the
  author quorum;
- frontier authoring and release verification obey absolute call/package
  deadlines and remain immediately cancellable by the user;
- a selected implementation is checked against an explicit requirement list
  and judge-defect register by a different frontier release engineer; and
- a build team's assembled final batch receives the same independent frontier
  inspection before the single approval card is created. Review is read-only:
  a typed blocking defect returns to the accountable producer and every
  downstream objective/semantic gate reruns on the replacement checkpoint.

Disabling Claude or Codex in the header or Settings intentionally removes that
seat from the required quorum. This is the supported way to request a smaller
council.

### Deterministic final assembly

A build-team package that combines accepted JavaScript and CSS into one HTML
deliverable declares `ASSEMBLY: HTML_INLINE` plus either an accepted template
path or `TEMPLATE: OWNER`. Accepted template paths are assembled with zero model
calls. `OWNER` permits one finite call that returns only a compact HTML skeleton
containing exact, standalone `GANGOF8:STYLE` and `GANGOF8:SCRIPT` directives.
Directives may not sit inside existing `<style>` or `<script>` elements because
each expands into a complete element of that kind. The coordinator
then verifies every dependency's accepted SHA-256 and expands every declared
source exactly once from staging.

Assembly uses no byte or character thresholds. Expanded source is never sent
through skill-result truncation, model context, or generic artifact repair.
Malformed, nested, missing, duplicate, undeclared, changed, non-UTF-8, or unsafe inline sources
fail the explicit assembly gate before delivery. The final assembled file is
then hash-checked and smoke-validated deterministically, exercised in a real
browser when interactive, and reviewed against the semantic acceptance list by
an independent frontier engineer. Assembly integrity is never treated as a
quality verdict.

## How an ordinary task works

An ordinary task uses either a focused lead or, with the Council profile, the
configured council as a panel:

```mermaid
flowchart TD
    S1["1. Classify the request"] --> S2["2. Call every panel seat"]
    S2 --> S3["3. Each seat works solo"]
    S3 --> S4{"Build task?"}
    S4 -->|Yes| S5["4. Each seat authors it"]
    S4 -->|No| S6
    S5 --> S6["5. Smoke-test candidates"]
    S6 --> S7["6. Parallel judge waves"]
    S7 --> S8["7. Chair ratifies result"]
    S8 --> S9["8. Frontier engineer QA"]
    S9 --> S10["9. Hold for 'promote'"]
```

1. The coordinator classifies the request and captures its source, output, and
   delivery context.
2. A focused run calls the lead and pulls specialist roles on demand. A Council
   run calls every configured and available panel seat; there is no automatic
   four-seat cap or latency-based benching.
3. Seats work independently so the first answer does not anchor the others.
   Discovery requests such as file reads, project searches, directory listings,
   and web lookups are resolved through the governed skill layer.
4. On a build task, each seat can author a complete namespaced candidate in the
   council workspace.
5. Candidate files are smoke-tested where supported. A required Claude/Codex
   failure returns to its author for code repair; it cannot be silently dropped.
6. Independent judges score anonymous candidates. Judges run in parallel waves;
   a unanimous first wave can stop the remaining judge calls early.
7. A strong codifier/chair ratifies or overrides the vote using evidence,
   closes every numbered judge defect, applies bounded surgical fixes, and can offer a separately validated
   integration candidate when Council integration review is enabled.
8. An independent frontier release engineer checks every frozen acceptance
   requirement without rewriting owner-controlled bytes. A blocking defect is
   routed to its producer; a malformed reviewer response retries only review.
   Candidate counts report authored and runnable totals separately.
9. The chosen output remains in a council-controlled space until its governed
   delivery action is approved.

When Council is selected, the panel roster is product intent, not a speed
setting. Performance work is therefore concentrated in concurrency, early
stopping, reduced serial model passes, and deterministic summaries. Choose
Focused for lead-driven work, or disable unwanted seats in Settings to change
the complete Council roster.

Ordinary deliberation proceeds automatically in bounded round blocks. If the
lead wants more rounds after the configured consent interval, the app asks
whether to continue, run a specific number of additional rounds, or compose
from the work already completed. Agent-call, wall-clock, delegation-depth, and
fan-out budgets remain hard limits.

## How a build-team goal works

Enter `/goal` in the dashboard composer for work that should be divided among
the council. For example:

```text
/goal Overhaul the application in C:\Projects\ExampleApp. Split the work into
owned frontend, backend, persistence, test, performance, and documentation
packages. Preserve current behavior and deliver the verified result back to
C:\Projects\ExampleApp.
```

New goals use `collaboration_mode=build_team` and
`delivery_mode=final_batch`.

```mermaid
flowchart TD
    subgraph PH1["1. Package graph"]
        B1["Define owners and deps"] --> B2{"Graph valid?"}
        B2 -->|"No, repair"| B1
    end

    subgraph PH2["2. Copy to staging"]
        C1["Private staging area"]
    end

    subgraph PH3["3. Owners build"]
        D1["Ready packages start"] --> D2["Owner authors paths"]
        D2 --> D3["Files hashed and staged"]
    end

    subgraph PH4["4. Verify packages"]
        E1["Syntax and runtime checks"] --> E2{"All pass?"}
        E2 -->|No| E3["Repair returns to owner"] --> E1
    end

    subgraph PH5["5. Release once"]
        F1["Deterministic assembly"] --> F2["Browser and frontier check"]
        F2 --> F3{"Approve batch?"}
        F3 -->|Deny| F4["Goal paused"]
        F3 -->|Approve| F5["Copy to delivery folder"]
    end

    PH1 -.-> PH2 -.-> PH3 -.-> PH4 -.-> PH5
```

### 1. The architect creates a package graph

The planner defines each package with:

- a unique package identifier and title;
- one enabled model owner;
- hard artifact dependencies and non-blocking interface dependencies;
- exclusive output paths;
- an explicit `RELEASE` subset that distinguishes user-facing deliverables
  from internal modules, build scripts, and QA evidence;
- required input files;
- an interface contract; and
- acceptance checks.

For a broad build, the planner creates only the natural package boundaries the
deliverable actually needs. A small job may reasonably need one package.
Package ownership and collaboration resources are separate: enabled models do
not receive artificial files merely to manufacture participation. The
configured code generator owns the primary source/release package when it is
available; other owners may take genuinely independent packages. Missing
owners are normalized across eligible owner seats, inferred file
dependencies are added, repeated output paths are sequenced, and cyclic hard
dependency plans are rejected. A hard `AFTER`/`REQUIRES` edge means verified
file bytes must exist before the owner can start. `CONTRACTS` remains
nonblocking only for descriptive work. HTML, CSS, and JavaScript consumers are
automatically promoted to hard dependencies and receive the exact accepted
provider bytes and SHA-256 hashes, so method names, time units, input semantics,
DOM hooks, and load order cannot drift behind matching prose.

If a generated package graph violates one of these deterministic contracts,
the coordinator sends the complete rejected plan and every exact validation
error back to the same architect for up to two constrained repair attempts.
Each attempt receives the full planning timeout. Packages start only after a
replacement graph passes the unchanged gate; repeated invalid plans pause with
no package sessions or partial output. Cancelling during a repair revokes the
planning lease and prevents later calls from resurrecting the goal. Set
`GANGOF8_GOAL_PLAN_REPAIR_ATTEMPTS` to change the default repair limit of `2`.

### 2. The source is copied into private staging

Each goal receives a persistent overlay at:

```text
data/goal-workspaces/<goal-id>/stage/
```

When an established source folder is known, it is copied into staging once.
Large generated or vendor trees such as `.git`, `node_modules`, virtual
environments, caches, `dist`, `build`, `vendor`, and `target` are skipped. The
real project remains read-only during package work.

An active workspace is used as the source when the goal text does not name a
project folder. Explicit source and delivery folders in the prompt take
precedence.

### 3. Owners build distinct pieces

Every package whose hard dependencies are satisfied is scheduled. A package
that only consumes another owner's declared interface can start immediately,
even while that provider is still working. Dashboard goals run in the
background, so a broad plan normally puts most or all enabled owners into its
first execution wave. Each package session remains accountable to its named
owner. Under Adaptive or Full Council participation, that owner first produces
a cohesive baseline and then every enabled collaboration resource receives the
actual baseline bytes with a deterministic review lens. Peers return
evidence-based findings and concrete `EDIT` patches. The owner must explicitly
accept, reject, or supersede each contribution and emits the integrated package
files in full.

Every output path in a package goes to its accountable owner in one cohesive
authoring call. Tightly coupled HTML, CSS, and JavaScript are never round-robin
mixed and then mislabeled as integrated. Independent packages run concurrently,
and each package's peer challenge wave fans out concurrently within the local
CLI and API resource limits. Existing-file revisions still use the owner and a
surgical edit path.

Each owner receives the package/interface sections, its exact output map, and
the actual hash-bound bytes of every hard dependency. A completed response that
misses an artifact envelope or exact path can receive one focused correction.
A timed-out or errored owner is not immediately repeated or replaced by a
mixture of sibling authors.

Artifact boundaries are explicit and path-exact:

```text
ARTIFACT: src/games/asteroids.js
<raw file bytes>
END_ARTIFACT
```

Only bytes inside that envelope become the file. Matching quote or Markdown
wrappers around a path are presentation syntax, not filename characters. A
package owner must use one of its exact contracted paths; a basename such as
`asteroids.js` cannot silently stand in for `src/games/asteroids.js`. Legacy
unfenced source replies receive a conservative cleanup pass for recognizable
trailing presentation headings, followed by the normal syntax gate.

Completed package files are hashed and accepted into shared staging. Hard
downstream owners read the actual verified bytes produced by upstream owners.
Runtime-linked owners wait for the accepted implementation and bind to its real
surface. A non-assembly integration/QA owner must sit after a broad runtime
graph; deterministic HTML assembly is concatenation, not integration.

When a standalone JavaScript package intentionally consumes an upstream
runtime that is still being built, Gang of 8 records its dynamic runtime check
as deferred instead of executing the module in a false empty environment.
Static checks and package acceptance checks still run immediately. The
assembled HTML/integration package remains responsible for the real end-to-end
runtime check.

### 4. Packages are verified before release

A package cannot complete when its planner contract is missing or malformed,
a required file is absent or empty, its own source does not parse, a dependency
changed unexpectedly, or an acceptance check fails. Per-file syntax,
acceptance commands, dependency compatibility, and runtime smoke checks are
separate evidence; one failure never suppresses the others. Static checks
recognized by the coordinator can run automatically. Functional test commands
remain separately approval-gated because they execute code.

`CHECK: NONE` is an explicit no-check declaration, not a shell command, and is
discarded both when a new plan is parsed and when an older persisted package is
verified. The deterministic HTML smoke harness supplies standard layout APIs
such as `ResizeObserver`, `IntersectionObserver`, `MutationObserver`, and the
CSS `style.setProperty()` surface so missing test doubles do not trigger an
expensive model rewrite. Key, pointer, timer, animation-frame, and load-handler
exceptions all fail the gate, including failures that occur only after input.

Cross-package runtime defects are attributed separately. If staged dependency
files conflict before the current package loads, the current owner is not asked
to rewrite unrelated code. Its independent syntax and acceptance checks still
run, and the incompatibility is carried to the frontier integration package,
which owns assembly-level reconciliation.

Validation and test repair loops are bounded. A failure is recorded honestly;
it does not become a successful milestone merely because the model stopped.
Deterministic cleanup runs before any model repair. A package repair returns to
the original owner and exact contracted path; a summarizer or validator does
not silently become the author. An unchanged repair is stopped rather than
spending another identical call. When a build package cannot recover, the goal
stops scheduling new work and enters `draining` while already-productive
siblings finish. It becomes `paused` only after every sibling is terminal, with
the staging directory intact for inspection and resume.

If deterministic final assembly proves that an accepted upstream HTML template
violated its directive structure, the failure is attributed to that template's
owning package. That exact upstream session is excluded from verified-work
recovery; the coordinator schedules the template package again before assembly
without another human checkpoint, while retaining all unrelated accepted
sibling packages. After a process restart, one Resume continues that repair.

### 5. The entire goal is released once

No package emits an incremental file-promotion approval, including promotions
suggested by a late repair or salvage response. After every package has passed,
Gang of 8 creates one release session containing only the planner's explicit
`RELEASE` manifest. Package `OUTPUTS` remain in staging unless they are also
named in `RELEASE`; this is how a single-file app releases `arcade.html` without
also moving its source modules, build scripts, and QA files. Deterministic
assembly first proves source integrity, then continues into real-browser and
independent frontier semantic acceptance. Interactive HTML fails closed when a
Chromium/Edge/Chrome acceptance run cannot be performed. The browser blocks
external requests, drives controls/keyboard/pointer input separately, sustains
runtime, captures page/console failures, and detects wholesale DOM/CSS selector
mismatches. If no destination
was provided, the app asks for one folder at this point. The dashboard then
shows one aggregate diff and two decisions:

- `Approve final batch`
- `Deny`

Approval is bound to the SHA-256 of every byte that passed the final gate.
Promotion rejects any staging drift after verification or approval, verifies
the prepared transaction copy, and verifies the destination after replacement.
Every destination file must also match the existence/hash baseline shown during
review. If a later replacement or hash check fails, Gang of 8 attempts to
restore the files already replaced.

This is a rollback-protected multi-file transaction, not a claim that a normal
filesystem can provide a truly atomic cross-file commit. Target drift, locked
files, permissions, and rollback failures are surfaced rather than hidden.

If the batch is denied, the goal is paused and its completed staging work is
retained. Resuming it creates a fresh release review. The user can also choose
to keep the final batch in staging instead of delivering it.

## Council roster and model configuration

The packaged profile uses **Full Council** for planned builds. Package count is
right-sized to the artifact, but participation is task-type neutral: one owner
authors a cohesive artifact while every healthy enabled seat is scheduled once
to research, challenge, improve, provide redundancy, synthesize, or verify the
real baseline. Targeted repairs reuse those completed reports instead of
replaying the council.

**Right-sizing defaults** (see `ARCHITECTURE-REVIEW.md`): package count follows
the deliverable's real structure (a single-file deliverable is exactly one
authoring package), while resource participation is independent of task type.
Planned builds have a resource roster containing every enabled registered
model, including DeepSeek when no named specialist role maps to it. Settings
provides three participation modes:

- **Focused** — package owner plus independent release verification.
- **Adaptive** (default) — use the enabled council for planned builds while
  keeping the package graph proportional to the artifact.
- **Full Council** — every enabled resource is scheduled against the real
  baseline; failures remain visible rather than silently shrinking the roster.

Environment variables still control ordinary panels and owner eligibility:

- `GANGOF8_PANEL_MODE=council` — convene every configured seat, plus enabled
  OpenRouter seats, on ordinary tasks (default: `duo`). A duo keeps the lead's
  seat and gives the other place to the remaining healthy seats in rotation,
  one step per run, so no seat is shut out by its position in a list.
- `GANGOF8_GOAL_FULL_ROSTER=1` — let enabled budget seats join build-team
  goals and allow multi-owner assembly of a single release artifact
  (default: frontier seats only, one owner per artifact).
- `GANGOF8_GOAL_MAX_MODEL_CALLS` — per-goal model-call budget (default
  `40`, `0` disables). A goal that reaches it pauses with a per-seat cost
  report; resuming grants another block. Spend shows on each goal card as
  `used/budget calls`.
- `GANGOF8_PORTFOLIO_MAX_MODEL_CALLS` — absolute ceiling for a read-only
  portfolio audit (default `24`). The actual per-run ceiling is the lower of
  this value, the generic goal budget, and the projected baseline plus two
  repair calls; it is frozen onto the goal before package work begins.

An explicit panel roster chosen in Settings controls ordinary panel sessions;
it does not remove enabled models from a goal's collaboration resource roster.

The real `cli` backend can register these local seats when their commands are
installed and authenticated:

- `claude`
- `codex`
- `gemini` — see below

Google retired the `gemini` CLI for personal accounts on June 18, 2026 and
moved them to the **Antigravity CLI** (`agy`). The Gemini seat therefore tries,
in order:

1. `agy`, on your Google subscription (no per-call charge);
2. the Gemini API key (`GEMINI_API_KEY` or Settings → API keys), billed per
   call, used when `agy` fails or is at its limit, and for image inputs;
3. the old `gemini` CLI, still served to Code Assist Standard/Enterprise.

The model label on every contribution names the route that ran:
`Antigravity default`, `gemini-3.1-pro-high (Antigravity)`, or
`… (API key fallback)`. Antigravity has no switch that turns its tools off, so
each call loads a hook that denies every tool before it runs; a reply produced
after a tool did run anyway is discarded. Antigravity rejects model ids it does
not list, so pick the Gemini model from its ids in Settings (they carry an
effort suffix such as `-high`); a pin it does not list runs on its default.
Each Antigravity call spends about 35 seconds starting up.

Settings can additionally enable these OpenRouter seats when an OpenRouter API
key is present:

- `deepseek`
- `glm`
- `qwen`
- `kimi`

The same OpenRouter key can enable **JEV intake routing**. JEV is not a fifth
OpenRouter seat and never joins the council. On an `Auto` run it evaluates a
small set of typed questions about the requested outcome before the route is
frozen, then Python combines those probabilities with attachments, explicit
operator choices, risk rules, and historical evaluations. If JEV is disabled,
unavailable, unconfident, or in shadow mode, the deterministic router remains
authoritative. JEV signals work in both directions: high build signals may
promote an expensive route, while an informational task type combined with low
substantial/decomposable scores can make `build_team` ineligible. Explicit
repeated units such as "evaluate every top-level app" remain deterministic
decomposition evidence for bounded portfolio packages. Settings can pin the
JEV version or run it in shadow-only mode.

The default CLI role mapping is:

| Role | Default seat |
|---|---|
| Lead, architect, implementer, code generator, summarizer | Claude |
| Knowledge retriever, researcher, red team | Gemini |
| API integrator, critic, fact validator | Codex |

Role mapping and panel membership are separate concepts. A model may be a
panelist in the full council and also perform a specialist role in a different
call. Settings supports:

- enabling or disabling local CLI seats;
- enabling or disabling OpenRouter seats;
- choosing an explicit panel roster;
- pinning a model per seat;
- pinning a different model for a specific role;
- setting per-CLI-seat timeouts;
- changing the lead and specialist role mapping;
- changing complexity budgets and round-consent cadence;
- enabling or disabling Council integration review; and
- selecting Focused, Adaptive, or Full Council build participation.

The header lists the seven brands—OpenAI, Anthropic, Gemini, DeepSeek, GLM,
Qwen, and Kimi—with a checkbox beside each. Each switch saves immediately
through the same settings API. When a seat is disabled, its adapter is not
registered or invoked and all of its roles are redistributed round-robin across
the remaining enabled seats. A single enabled model therefore inherits the
entire role map. If every model is disabled, new task submission fails with a
clear prompt to enable at least one. OpenRouter seats still need an API key to
answer calls. Role-specific model pins remain attached to their originally
configured provider: an inherited Gemini role never receives a Claude, Codex,
or OpenRouter model identifier, and the original pin becomes active again if
that provider is re-enabled.

Backend and roster changes apply to new sessions. A running or paused session
keeps the backend, panel, timeouts, and workflow version with which it started.
Persisted goals created before the build-team overhaul keep their legacy
tournament/milestone semantics; start a new `/goal` to use owned packages and
final-batch delivery.

## Live observability and seat health

The dashboard streams the run instead of making you reconstruct it from
status pills (see `NEXT-LEVEL.md` for the design rationale):

- **Live activity feed** — a persistent pane fed by `GET /events/stream`
  (SSE). Every coordinator event appears the moment it happens — authoring
  progress, gates passing, fault attribution, package reopens, escalations,
  budget stops — with clickable rows that jump to the session.
- **Seat health badges** — the header shows each panel seat as
  🟢 healthy · 🟡 degraded (capacity/timeout — still schedulable) ·
  🔴 unavailable (quota exhausted, auth expired, or CLI offline), with the
  provider's own message on hover. Health is fed by every adapter call and
  *consulted by scheduling*: pending packages transfer away from a
  hard-unavailable owner before a session opens, escalation targets and the
  release-verifier pool skip dead seats, and a goal stopped by a seat outage
  says so plainly ("seat claude is unavailable (quota exhausted): monthly
  spend limit…") instead of surfacing a downstream symptom.
- **Plain-language "now" line** — every goal card states its current
  activity in one sentence: "claude authoring game.html (12,345 chars
  streamed)", "waiting for your release approval", "paused — budget
  reached".
- **Goal story (📜)** — one click renders the goal's complete ordered
  timeline merged from all of its sessions, topped by a postmortem: model
  calls per seat against the budget, packages with owners and checkpointed
  repair branches, and attempts split honestly into completed / lost to seat
  outages / interrupted / failed.
- **Output tail** — while a streaming seat is authoring, the session view
  shows the last few hundred characters the model is literally writing.
- **Long-call check-in** — after five minutes, the dashboard asks whether to
  keep waiting, stop only that model, or cancel the run. This covers local CLI
  seats, OpenRouter seats, and goal planning whether they are streaming or
  still waiting for first output. Keeping waiting does not restart the call.

### Research packages

A single-artifact goal is capped at **one authoring package**: one owner writes
the complete file end to end. Splitting authorship of one file across owners is
what turned a single HTML page into nine staged files across eight owners and
283 model calls, with every defect on a seam.

That cap is about authorship, not about the work. When the deliverable carries a
large body of content — N recipes, chapters, entries, a glossary, a dataset —
the architect may add **research packages** that gather it in parallel:

- outputs are data only (`.json`, `.md`, `.csv`, `.yaml`, `.txt`),
- `RELEASE: NONE`, so nothing they produce reaches the user directly,
- named in the authoring package's `AFTER:` list, so the author embeds them,
- split by content range and assigned across **every enabled seat**, including
  the OpenRouter seats that are otherwise idle during a goal.

Two seats researching different recipes share no interface, so there is nothing
for them to disagree about — while handing two owners "the CSS half" of one file
creates several seams. The validator enforces that distinction structurally
rather than trusting a label: a package qualifies only when every output is a
data file and none of them is released, so a staged markup fragment is still
rejected as authorship.

Portfolio audits are the explicit exception to the usual one-research-package
cap. Top-level folders are divided into disjoint evidence dossiers (roughly five
apps each), those dossiers run in focused mode, and one owner authors the final
report from every accepted dossier. A deterministic coverage gate requires an
evidence-backed record and ranked-summary entry for every folder before a
frontier verifier is called.

## Timeouts, failures, and recovery

Every provider call now has an absolute ceiling as well as live progress and
operator cancellation. Buffered CLI and streaming OpenRouter calls default to
15 minutes; a complete package—owner, council, integration, and recovery—has a
45-minute deadline. OpenRouter additionally stops after three minutes without
model output. Reasoning tokens remain visible progress, but they do not extend
the absolute deadline. The dashboard still offers **Keep waiting**, **Stop this
model**, and **Cancel run/goal** at the check-in interval; Keep waiting never
restarts the call or overrides its ceiling.

Release handling distinguishes five semantic-review results: `pass`,
`blocking_fail`, `nonblocking`, `protocol_invalid`, and `unavailable`. Only a
typed blocking defect mapped to a frozen criterion and producing source can
open a repair branch. Protocol and transport failures retry the verifier only.
The objectively verified checkpoint remains active throughout.

Gang of 8 handles failures as follows:

- an unavailable local Claude or Codex login is detected before a CLI-backed
  ordinary run and recorded as degraded council health;
- a failed primary build falls over to the council's hot-standby candidate,
  which is executed, not merely recorded;
- a release reviewer that is out of quota (for example "You've hit your session
  limit") is tried once, then the review moves to another enabled seat that did
  not author the release; if no seat can review it, the goal pauses for a
  retry instead of failing;
- a release reviewer's findings are split into blocking and advisory. Defects
  labelled `NON-BLOCKING`, cosmetic, or listed under a passing verdict never
  send a verified release back, and blocking findings reach the owner's retry
  instructions word for word;
- acceptance criteria are phase-aware: staged semantic content is reviewed
  before release, destination existence is checked by the promotion
  transaction, and response requirements are fulfilled only after promotion;
- a repair that reproduces byte-identical output is rejected before another
  verifier call. A portfolio takeover that drops more than 30% of a complete
  accepted report is likewise rejected while the stronger baseline is retained;
- an explicitly configured hard deadline is reported as installation policy,
  never inferred merely from elapsed time;
- outside build-team packages, a frontier tournament author returning a stub or
  transient error is re-called as the same implementation owner; a missing or
  non-runnable required frontier candidate stops delivery instead of degrading
  silently;
- package authoring, queueing, council review, integration, and repair share one
  absolute package deadline; a deployment may override or disable it explicitly;
- a timeout/error is never retried against the same author. Only its unresolved
  exact paths may be reassigned once to a healthy sibling, which must author new
  artifacts during the recovery wave. Completed sibling outputs are
  preserved, and the original and delivering authors remain in the audit trail;
- a completed protocol/path miss can receive one focused exact-path correction;
  no assignment or timeout decision uses guessed file byte or token counts;
- deterministic assembly spends only its one compact-template call;
- streaming calls persist separate reasoning/answer progress, enforce an
  output-stall cutoff, and also obey the absolute call deadline;
- bounded artifact and test repair loops re-run verification after changes,
  stay on the exact path, and return package code to its owner;
- an OpenRouter call that produces **no token** for `GANGOF8_OPENROUTER_OUTPUT_STALL_TIMEOUT`
  seconds is cut off. It measures silence rather than elapsed time, so a long
  productive stream is never interrupted while a dead connection is not waited on;
- a lead synthesis that only announces the work is retried **on a different
  seat**, not re-asked of the model that just failed; when no other seat is
  available the original same-seat nudge remains the fallback;
- in best-of-N, a winner whose approved `BUILD` produces nothing is replaced by
  the **next-ranked candidate** before any model is asked to repair it. Judges
  score a candidate by reading it, and whether it runs is only known once the
  build executes, so a failed build often means this candidate rather than this
  task. It costs no model call and no new approval;
- exhausted recovery does not report success;
- cancellation immediately closes registered HTTP/CLI work, revokes the worker
  lease, clears persisted active calls, and records the session terminal, so a
  late background worker cannot overwrite newer authoritative state; and
- after a server restart, terminal package transitions are replayed without a
  model call, already-passed release reviews resume at the deterministic
  promotion step, dependency-ready work is rescheduled, and the interrupted
  attempt keeps its failed producer and latest failure. A God-mode goal
  interrupted mid-package resumes on its own; a manual goal is parked as
  paused for Resume;
- a coordinator transition exception receives one bounded deterministic replay;
  if the same fault repeats, the goal becomes explicitly paused/failed with the
  causal error instead of remaining permanently `running` with no worker.

Resume is available after draining completes. It first scans the audit store for a successful, already-verified attempt
from the same package owner. If its complete required manifest still exists,
Gang of 8 adopts those exact files into staging and marks the package complete
instead of paying the model to redo it. Failed packages are reset together,
healthy sibling package bindings are preserved, and every ready branch is
scheduled—not just the first package index. The goal epoch is preserved on
resume so a healthy sibling cannot be invalidated merely because another
package failed.

Restart recovery cannot resume an operating-system subprocess in place, but it
does persist the package phase, owner baseline actions, completed council
assignments, candidate checkpoint, and build recipe. Resume creates a clean
worker, reuses that durable evidence, completes only unfinished participation,
and deterministically replays the downstream build/gates. A fully verified
session is adopted directly without another model call.

The dashboard groups retry sessions under their parent goal. Each package row
shows its accountable owner, exact-output author count, effective session
state, session attempt count, total model-call attempts, blockers, and active
model calls. The goal/session read-only APIs also expose the current
file-to-author map, append-only per-file author history, attempt counts, author
failures, optional deadline, package wall time, and aggregate elapsed time across
successful and failed model attempts. Streaming calls
report output characters and whether they are
waiting for first output; calls show either their hard deadline or "no hard
deadline", and streaming providers show an independent no-output limit only
when the installation explicitly configures one. The goal card exposes the
`draining` state, aggregates approval/input blockers, and selects the actionable
session, so a cancelled goal cannot continue to look like an active
deliberation and a release approval is not hidden behind an arbitrary package.
Package-attempt history is retained in the goal API. Resume immediately selects
the new attempt; if a historical failed attempt is opened directly, it is
labelled historical and points to the running retry. Package briefs omit live
status words because their text is a start-time snapshot, while the goal card
and build-team roster always render the current authoritative package state.

The top of the dashboard's history rail includes **Delete all** for clearing local
history. It opens one confirmation dialog with **No** and **Yes, delete all**;
no confirmation phrase must be typed. Confirming cancels any active sessions or
goals and permanently removes all session records, goal records, transcripts,
audit logs, and the visible activity feed. Generated project files and promoted
deliverables are not deleted.

## Workspaces, staging, and delivery boundaries

Gang of 8 uses several intentionally different file spaces:

| Space | Purpose | Direct model writes? | Human delivery approval? |
|---|---|---:|---:|
| Session sandbox | Disposable per-session scratch work | Yes | No |
| Active workspace | Registered council work area captured by new sessions | Yes | No |
| Goal staging | Persistent shared overlay for one build-team goal | Yes, through package ownership | No per-file approval |
| Established/delivery folder | The user's real project or requested output folder | No | Yes |

Paths are resolved inside their selected root. Attempts to escape a workspace
with absolute-path tricks or `..` traversal are rejected. An explicit “read
from A, save to B” request keeps the source and delivery roots separate, so a
source is not overwritten merely because it was read.

The active workspace can be selected in the dashboard or managed from the CLI:

```powershell
.\.venv\Scripts\python.exe cli.py workspace list
.\.venv\Scripts\python.exe cli.py workspace add my-project C:\Projects\MyProject
.\.venv\Scripts\python.exe cli.py workspace use WORKSPACE_ID
.\.venv\Scripts\python.exe cli.py workspace none
```

`workspace empty` deletes the contents of the active council workspace. It does
not empty an established delivery folder, but it is still destructive and
should be used carefully.

## Governed skills and approvals

Models do not receive unrestricted native shell or filesystem access. They
request named actions, which Gang of 8 validates and executes.

| Skill | Purpose | Approval behavior |
|---|---|---|
| `read_file` | Read from an allowed space | No approval |
| `search_project` | Search names and file contents | No approval |
| `list_dir` | List an allowed directory | No approval |
| `git_snapshot` | Inspect branch, HEAD, upstream drift, and bounded working-tree status without fetching or mutating Git | No approval |
| `web_search`, `web_fetch` | Retrieve current public information | No approval |
| `write_file` | Write a file in a council space | No approval |
| `edit_file` | Replace a unique snippet in a council-space file | No approval |
| `run_tests` | Run bounded verification in a council space | Recognized static checks can auto-run; functional execution requires approval |
| `install_deps` | Fetch the third-party packages a build imports, into this session only | Approval required |
| `build_artifact` | Run a declared command and capture the files it produces — the only governed route to a binary deliverable | Approval required |
| `stage` | Move sandbox work into an active council workspace | No approval |
| `promote` | Copy an ordinary session artifact to the real destination | Approval required |
| `promote_batch` | Release a goal's complete verified manifest | One final-batch approval required |

An ordinary session can grant a standing approval for a category with
`approve_all`, avoiding repeated approvals of the same category in that
session. Build-team goals do not rely on standing per-file promotion approval;
they suppress intermediate promotions and create one `promote_batch` action.
`install_deps` is checked before you are asked: the coordinator reads installed
metadata and drops any package the build interpreter can already import, so a
request that is entirely satisfied never raises an approval at all. Anything it
cannot prove — a declared extra, an unparsable version bound — falls through to
installing.

A `build_artifact` that exits cleanly without producing what it declared fails,
and the failure names **what the build actually wrote**, so a mismatch between
the declared `PRODUCES:` name and the file the script emits is correctable in one
round instead of provoking a blind rewrite. If a failing build blames a package
that is demonstrably installed, the repair round is told so explicitly and
forbidden from proposing the install.

The live, reader-safe v1 catalogue is available at `GET /capabilities`.
Dispatch revalidates roles, declared inputs, permitted spaces, and the trusted
handler, including when resuming older persisted sessions.

## Installation

### Requirements

- Python 3.12 or later
- A modern browser
- Node.js 25 or newer (26 LTS recommended) for the JavaScript runtime checks.
  Model-written scripts run confined, with no file, program or network access;
  without a Node that can do this, those checks are skipped
- For the real backend: one or more supported model CLIs installed on `PATH`
  and authenticated. The Claude and Codex seats use your login but not your
  personal setup (connectors, plugins, hooks, skills); Codex keeps only your
  model, reasoning effort and Windows sandbox mode
- For optional API seats: an OpenRouter API key

Create a virtual environment and install the project:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e .
```

Install the development dependencies when working on the codebase:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

There is no separate `requirements.txt`; `pyproject.toml` is the dependency
source of truth.

## Starting and stopping the app

For real agents:

```powershell
.\.venv\Scripts\python.exe cli.py serve --backend cli
```

For a free, deterministic offline smoke run:

```powershell
.\.venv\Scripts\python.exe cli.py serve --backend mock
```

Then open [http://127.0.0.1:8790/](http://127.0.0.1:8790/).

Double-click (or double-click-equivalent) launchers are included for all
three platforms. All of them select the `cli` backend by default — edit the
`BACKEND` variable near the top of the script to switch to `mock` for a free,
offline run — and only one instance can hold port 8790 at a time:

- **Windows**: `Launch Gang of 8.bat` (visible server window) or
  `Launch Gang of 8 (no window).vbs` (hidden, opens the browser). Stop with
  `Stop Gang of 8.bat`.
- **macOS**: `Launch Gang of 8.command` (Terminal window) or
  `Launch Gang of 8 (no window).command` (detached, no window left open).
  Stop with `Stop Gang of 8.command`.
- **Linux**: `./launch-gangof8.sh` (foreground) or
  `./launch-gangof8-background.sh` (detached). Stop with
  `./stop-gangof8.sh`. Run these from a terminal — most file managers don't
  execute `.sh` files on double-click by default.

Launching while an instance is already running opens the existing dashboard
instead of starting a duplicate — a second `Service` would otherwise run its
crash-recovery step against the same data and could park an in-flight
goal/session the real instance is still actively working on.

Check the running service without opening the dashboard:

```powershell
Invoke-RestMethod http://127.0.0.1:8790/health
Invoke-RestMethod http://127.0.0.1:8790/diagnostics
```

The default programmatic backend is `mock` unless `--backend`, persisted
Settings, or `GANGOF8_BACKEND` selects `cli`. The launcher scripts above
explicitly select `cli`.

## First-run checklist

1. Open Settings and select the `cli` backend.
2. Confirm Claude, Codex, and Gemini availability. Install/authenticate any
   missing local CLI you intend to use. For Gemini install the Antigravity CLI
   (`agy`) and sign in once; `agy models` lists what your account can run.
3. Add an OpenRouter key and enable the four optional API seats if you want the
   full seven-model council.
4. Review model pins and role assignments.
5. Register an active workspace if you want new tasks/goals to use a default
   project folder.
6. Start with an ordinary question to verify the council, then use `/goal` for
   work that should be decomposed into owned packages.

The Settings page shows the effective seat/model catalog. Its model list is
refreshed from the public OpenRouter catalog with an offline fallback. Gemini's
list shows the Antigravity CLI's model ids first, then the API key's.

## Attachments and conversation follow-ups

The dashboard accepts text, PDF, and image attachments. Uploads are stored
locally and their extracted text or image references are folded into the task.
After a session finishes, a follow-up continues the same conversation with the
prior user/council turns as context. A follow-up is another deliberation, not an
unlogged mutation of the earlier result.

## CLI reference

The CLI supports ordinary sessions and workspace administration. Build-team
goals are currently started through the dashboard or HTTP API.

```text
python cli.py submit <text> [--source NAME] [--backend mock|cli]
python cli.py serve [--host 127.0.0.1] [--port 8790] [--backend mock|cli]
                    [--allow-remote]
python cli.py list
python cli.py status <session-id>
python cli.py log <session-id>
python cli.py pending
python cli.py approve <session-id> <approval-id> [--by NAME] [--all]
python cli.py deny <session-id> <approval-id> [--by NAME]
python cli.py inputs
python cli.py answer <session-id> <input-id> <text...> [--by NAME]
python cli.py decline <session-id> <input-id> [--by NAME]
python cli.py workspace list
python cli.py workspace add <name> <root>
python cli.py workspace use <workspace-id>
python cli.py workspace none
python cli.py workspace empty
```

Examples:

```powershell
.\.venv\Scripts\python.exe cli.py submit "Review this architecture" --backend cli
.\.venv\Scripts\python.exe cli.py pending
.\.venv\Scripts\python.exe cli.py status s_20260713_ab12cd34
.\.venv\Scripts\python.exe cli.py log s_20260713_ab12cd34
```

## HTTP API

The dashboard uses the same FastAPI surface available to local automation.
OpenAPI documentation is available at
[http://127.0.0.1:8790/docs](http://127.0.0.1:8790/docs) while the app is
running.

### Core routes

| Method and route | Purpose |
|---|---|
| `GET /health` | Process health, version, and active backend |
| `GET /diagnostics` | Redacted runtime and seat diagnostics |
| `POST /tasks/preview` | Infer an editable Outcome Contract and explain the route before council work; Auto may consult JEV |
| `POST /tasks` | Submit a reviewed contract with `auto`, `focused`, `council`, or `build_team`; response `kind` is `session` or `goal` |
| `POST /uploads` | Store a base64 attachment and return its upload ID |
| `GET /sessions` | List sessions |
| `GET /sessions/{id}` | Full persisted session, health, and run summary |
| `GET /sessions/{id}/timeline` | Readable event timeline |
| `POST /sessions/{id}/clone` | Return a clean editable template or start a fresh independent run |
| `GET /sessions/{id}/artifacts` | Candidate/verified/delivered artifact manifest |
| `GET /sessions/{id}/artifacts/{artifact_id}/preview` | Bounded safe preview |
| `GET /sessions/{id}/artifacts/{artifact_id}/download` | Download the exact recorded artifact |
| `GET`, `POST /sessions/{id}/commands` | Inspect or add durable steering and one-shot budget/finish commands |
| `DELETE /sessions/{id}/commands/{command_id}` | Revoke a command that has not already applied |
| `PUT /sessions/{id}/evaluation` | Idempotently rate a terminal outcome for future routing evidence |
| `GET /goals/{id}/timeline` | The whole goal's ordered story plus a derived postmortem (spend per seat, attempts split into completed / seat-outage / interrupted) |
| `GET /seats` | Live per-seat health: state, reason, since — fed by every adapter call's outcome |
| `GET /events/stream` | Server-Sent Events: every coordinator event as it happens, rendered through the human-readable vocabulary (the dashboard's live feed) |
| `DELETE /history` | Cancel active work and permanently delete all session, goal, transcript, and audit-log history; requires the dashboard's guarded confirmation payload |
| `POST /sessions/{id}/followup` | Continue a completed conversation |
| `POST /sessions/{id}/cancel` | Cancel a live session |
| `POST /sessions/{id}/calls/{call_id}/stop` | Stop one supervised API call while sibling seats and the run continue |
| `POST /sessions/{id}/approvals/{approval_id}` | Approve or deny an action |
| `POST /sessions/{id}/inputs/{input_id}` | Answer or decline a question |
| `GET /approvals` | List pending approvals |
| `GET /inputs` | List pending questions |
| `POST /goals` | Create and optionally background a build-team goal |
| `GET /goals`, `GET /goals/{id}` | List or inspect goals, including aggregate blockers, active calls, attempts, and the actionable session |
| `POST /goals/{id}/resume` | Resume a paused goal |
| `POST /goals/{id}/cancel` | Cancel a goal |
| `POST /goals/{id}/clone` | Copy a goal into a clean draft or freshly planned run |
| `GET`, `POST /playbooks` | List or create portable reusable run templates |
| `PUT`, `DELETE /playbooks/{id}` | Update or delete a playbook without affecting past runs |
| `POST /playbooks/{id}/run` | Start a fresh run from a playbook |
| `GET /capabilities` | Reader-safe versioned capability manifest |
| `GET /settings`, `PUT /settings` | Read or patch persisted settings |
| `GET /settings/seats` | Inspect seat and model availability |
| `GET /settings/profile` | Export the current versioned, non-secret portable profile |
| `POST /settings/profile` | Validate and load a portable profile |
| `POST /settings/profile/default` | Load the packaged `default-settings.json` profile |
| `PUT /settings/api-keys/{name}` | Store `openrouter` or `gemini` locally |
| `GET /workspaces`, `POST /workspaces` | List or register workspaces |
| `PUT /workspaces/active` | Select or clear the active workspace |

### Submit and poll an ordinary task

```powershell
$body = @{
  text = "Assess the current application architecture"
  source = "automation"
  background = $true
  execution_profile = "auto"
} | ConvertTo-Json

$preview = Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8790/tasks/preview" `
  -ContentType "application/json" -Body $body

$reviewed = @{
  text = "Assess the current application architecture"
  source = "automation"
  background = $true
  execution_profile = "auto"
  outcome_contract = $preview.outcome_contract
} | ConvertTo-Json -Depth 8

$request = @{
  Method = "Post"
  Uri = "http://127.0.0.1:8790/tasks"
  ContentType = "application/json"
  Body = $reviewed
}
$run = Invoke-RestMethod @request

Invoke-RestMethod "http://127.0.0.1:8790/sessions/$($run.session_id)"
```

### Start and poll a build-team goal

```powershell
$body = @{
  text = "Overhaul C:\Projects\ExampleApp and deliver the verified files there"
  background = $true
} | ConvertTo-Json

$request = @{
  Method = "Post"
  Uri = "http://127.0.0.1:8790/goals"
  ContentType = "application/json"
  Body = $body
}
$goal = Invoke-RestMethod @request

Invoke-RestMethod "http://127.0.0.1:8790/goals/$($goal.goal_id)"
```

### Resolve the final batch approval

The goal record exposes `release_session_id`. Fetch that session, select its
pending approval, and resolve it:

```powershell
$session = Invoke-RestMethod -Uri "http://127.0.0.1:8790/sessions/$($goal.release_session_id)"
$approval = $session.approvals | Where-Object status -eq "pending" | Select-Object -First 1

$decision = @{ approved = $true; by = "automation"; background = $true } |
  ConvertTo-Json

$request = @{
  Method = "Post"
  Uri = "http://127.0.0.1:8790/sessions/$($session.session_id)/approvals/$($approval.approval_id)"
  ContentType = "application/json"
  Body = $decision
}
Invoke-RestMethod @request
```

## Configuration and environment variables

Editable non-secret settings are stored in `data/settings.json`. When that file
does not yet exist on a normal application start, Gang of 8 loads the packaged
`gangof8/default-settings.json` profile as the new-install baseline. Persisted
settings replace that baseline thereafter. An explicit backend argument (the
CLI and launcher set this from `GANGOF8_BACKEND`) still takes precedence for
the running service. API-key environment variables always override locally
stored keys.

### Portable settings profiles

Open **Settings → Portable settings profile** to use the three profile actions:

- **Export saved profile** downloads `gangof8-settings-profile.json` from the
  currently persisted settings.
- **Import profile…** validates and loads a profile from another installation.
- **Load packaged defaults** restores the versioned profile shipped with this
  build.

A profile includes:

- the backend, enabled local CLI seats, their selected models, and routine
  timeout preferences;
- enabled OpenRouter seats and exact model slugs;
- the explicit panel roster, full role-to-seat mapping, and per-role model
  pins;
- budget overrides, risk boundary, composer controls, consent-round interval,
  and the council integration-review preference; and
- dashboard polling and finished-section collapse preferences.

A profile explicitly cannot include API keys or other secrets, registered or
active workspaces, sandbox/delivery/source paths, uploads, sessions, goals, or
other installation state. Unknown fields are rejected during import instead of
being silently accepted. Loading is transactional: an invalid runtime mapping
does not overwrite the previous `settings.json`.

The sandbox is intentionally installation-specific. Unless
`GANGOF8_SANDBOX` is explicitly set for that machine, each install derives it
from the operating system: `%LOCALAPPDATA%\GangOf8\sandbox` on Windows and a
Gang of 8 subdirectory under the system temporary directory elsewhere.

The same workflow is available through the API. For example:

```powershell
# Export
Invoke-RestMethod http://127.0.0.1:8790/settings/profile |
  ConvertTo-Json -Depth 20 |
  Set-Content -Encoding utf8 gangof8-settings-profile.json

# Import
$profile = Get-Content -Raw gangof8-settings-profile.json
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8790/settings/profile `
  -ContentType application/json -Body $profile

# Restore the profile bundled with this build
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8790/settings/profile/default
```

Common environment variables:

| Variable | Purpose | Default |
|---|---|---|
| `GANGOF8_BACKEND` | `mock` or `cli` | `mock` |
| `GANGOF8_DATA` | Persistent application-data directory | Repository `data/` |
| `GANGOF8_SANDBOX` | Per-session scratch root | `%LOCALAPPDATA%\GangOf8\sandbox` on Windows |
| `GANGOF8_SANDBOX_KEEP` | Recent inactive sandboxes retained | `25` |
| `GANGOF8_MAX_PARALLEL_AGENTS` | Concurrent local CLI subprocesses | `4` |
| `GANGOF8_MAX_PARALLEL_API_AGENTS` | Concurrent API-backed calls | `8` |
| `GANGOF8_MODEL_OPERATOR_CHECKIN_SECONDS` | Ask whether to keep waiting, stop one model, or cancel | `300` |
| `GANGOF8_LEAD_TIMEOUT` | Optional narrower lead-call deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_GOAL_PLAN_TIMEOUT` | Optional narrower goal-planning deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_PANEL_AUTHOR_TIMEOUT` | Optional narrower package/panel authoring deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_PANEL_RETRY_TIMEOUT` | Optional narrower focused recovery deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_FRONTIER_AUTHOR_SEATS` | Comma-separated required implementation seats | `claude,codex` |
| `GANGOF8_FRONTIER_AUTHOR_TIMEOUT` | Optional narrower frontier-author deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_PACKAGE_AUTHOR_DEADLINE` | Absolute shared package deadline covering author/council/integration/recovery; `0` disables | `2700` |
| `GANGOF8_FRONTIER_AUTHOR_RECOVERY_ATTEMPTS` | Same-owner recovery calls for non-build-team frontier tournament authors | `1` |
| `GANGOF8_FRONTIER_VERIFY_TIMEOUT` | Optional narrower independent release-review deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_FRONTIER_VERIFY_ATTEMPTS` | Reviewer protocol-attempt ceiling; a valid PASS/FAIL is never repeated unchanged | `2` |
| `GANGOF8_OPENROUTER_OUTPUT_STALL_TIMEOUT` | Cut off an OpenRouter call that has produced no token for this long. Measures silence, not duration, so a productive stream is never interrupted; `0` disables | `180` |
| `GANGOF8_OPENROUTER_HARD_TIMEOUT` | Absolute hard deadline for streaming OpenRouter calls; `0` disables | `900` |
| `GANGOF8_JEV_ENDPOINT` | OpenRouter typed Decisions endpoint used only during Auto intake routing | `https://openrouter.ai/api/alpha/decisions` |
| `GANGOF8_JEV_MODEL` | Version-pinned JEV routing model | `typesafe/jev-1.13` |
| `GANGOF8_JEV_TIMEOUT` | Hard deadline for the intake decision call | `10` |
| `GANGOF8_JEV_CONFIDENCE_THRESHOLD` | Minimum Choice/probability confidence before JEV may revise task type | `0.55` |
| `GANGOF8_JEV_CACHE_TTL` | Seconds a matching preview/submission decision is reused | `300` |
| `GANGOF8_JEV_STATE_MAX_CHARS` | Maximum bounded intake-state size sent to JEV | `60000` |
| `GANGOF8_GOAL_WORKSPACE_ROOT` | Neutral fallback staging root when a goal's source contains Gang of 8's data directory | OS-local GangOf8 data folder |
| `GANGOF8_BUFFERED_CALL_HARD_TIMEOUT` | Absolute hard deadline for buffered CLI calls | `900` |
| `GANGOF8_OPENROUTER_OPERATOR_CHECKIN_SECONDS` | Legacy alias for the model check-in interval | `300` |
| `GANGOF8_CODIFIER_TIMEOUT` | Optional narrower finishing-pass deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_JUDGE_TIMEOUT` | Optional narrower candidate-judge deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_MAX_JUDGES` | Maximum blind judges | `3` |
| `GANGOF8_JUDGE_FIRST_WAVE` | Judges called before early-stop evaluation | `2` |
| `GANGOF8_BATCH_PROMOTE_DIFF_MAX_CHARS` | Aggregate final-batch diff display cap | `60000` |
| `GANGOF8_ALLOW_REMOTE` | Allow non-loopback serving; `serve` also needs `--allow-remote` | unset |
| `GANGOF8_AGENT_TIMEOUT_DEFAULT` | Optional narrower generic deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_CLAUDE_TIMEOUT`, `GANGOF8_CODEX_TIMEOUT`, `GANGOF8_GEMINI_TIMEOUT` | Optional narrower per-CLI-seat deadline; `0` uses the global call ceiling | `0` |
| `GANGOF8_DUO_PANEL_SIZE` | Seats a `duo` panel convenes (lead + reviewers) | `2` |
| `GANGOF8_REVIEW` | Independent pre-delivery review of every result | `1` |
| `GANGOF8_REVIEW_BLOCKS` | A confirmed FAIL refuses delivery | `1` |
| `GANGOF8_REVIEW_CONFIRM` | Require a second, different seat to confirm a FAIL | `1` |
| `GANGOF8_REVIEW_SEAT_ATTEMPTS` | Seats tried before the review is abandoned | `2` |
| `GANGOF8_REVIEW_TIMEOUT` | Review-call deadline | `180` |
| `GANGOF8_REVIEW_FILE_MAX_CHARS` | Bytes of a deliverable shown to the reviewer | see `config.py` |
| `GANGOF8_INTENT` | Intent pass: `auto`, `on`, `off` — one cheap call that decides what the task MEANS | `auto` |
| `GANGOF8_INTENT_SEAT` | Seat used for the intent pass | first enabled |
| `GANGOF8_INTENT_TIMEOUT` | Intent-pass deadline | `90` |
| `GANGOF8_INTENT_CLARIFY` | Ask the human when intent stays ambiguous | `1` |
| `GANGOF8_INTENT_CLARIFY_CONFIDENCE` | Confidence below which the run asks | see `config.py` |
| `GANGOF8_BUILD_TIMEOUT` | `BUILD` command deadline | `600` |
| `GANGOF8_BUILD_OUTPUT_MAX_CHARS` | Build console output kept in the record | see `config.py` |
| `GANGOF8_INSTALL_TIMEOUT` | `INSTALL` (pip) deadline | `600` |
| `GANGOF8_WEB` | Enable governed web lookups | `1` |
| `GANGOF8_WEB_MODEL` | Model used for Google Search grounding | see `config.py` |
| `GANGOF8_MAX_SESSION_DELEGATIONS` | Delegation fan-out ceiling per session | see `config.py` |
| `GANGOF8_MAX_PARALLEL_SMOKE` | Concurrent headless smoke checks | see `config.py` |
| `GANGOF8_BEST_OF_N_CANDIDATE_RECOVERY_ATTEMPTS` | Same-seat retries for a candidate that produced nothing usable | `1` |
| `GANGOF8_BEST_OF_N_LINKED_CANDIDATE_MAX_BYTES` | Cap on a linked multi-file candidate | see `config.py` |
| `GANGOF8_PROMOTE_SHRINK_FRACTION`, `GANGOF8_PROMOTE_SHRINK_MIN_BYTES` | Warn when a promote would shrink an existing file sharply | see `config.py` |
| `GANGOF8_ASSEMBLY_FAULT_STREAK_LIMIT`, `GANGOF8_ASSEMBLY_FAULT_ESCALATE_AT` | Deterministic-assembly fault tolerance before escalation | see `config.py` |
| `GANGOF8_RELEASE_VERIFIER_TRANSPORT_RETRIES`, `GANGOF8_RELEASE_VERIFIER_TRANSPORT_BACKOFF` | Retry policy for a release verifier lost to transport errors | see `config.py` |
| `GANGOF8_MAX_SKILL_REQUESTS` | File/folder/web reads a seat may request per turn (they ride in the same model call; a seat gets up to 6 turns) | `16` |
| `GANGOF8_LIST_DIR_MAX_ENTRIES`, `GANGOF8_LIST_DIR_MAX_CHARS` | Size of one folder listing returned to a seat | `1000`, `12000` |
| `GANGOF8_OVERVIEW_TREE_MAX_CHARS`, `GANGOF8_OVERVIEW_MAX_CHARS` | Folder map, and the whole up-front overview, shown to every seat when a task names a folder | `8000`, `19500` |
| `GANGOF8_PORTFOLIO_OVERVIEW_MAX_CHARS` | Evidence-map limit for reviews spanning several top-level apps | `45000` |
| `GANGOF8_REVISION_SOURCE_MAX_CHARS` | Source bytes shown to a follow-up revision | see `config.py` |
| `GANGOF8_CLI_SCRATCH_MAX_AGE_HOURS` | Age at which local CLI seat scratch is swept | see `config.py` |
| `GANGOF8_UNGOVERNED_ORPHAN_KEEP` | Ungoverned CLI writes retained for inspection | see `config.py` |
| `GANGOF8_OPENROUTER_ENDPOINT`, `GANGOF8_OPENROUTER_DATA` | OpenRouter endpoint / data directory overrides | provider defaults |
| `GANGOF8_MODEL_CATALOG_URL` | Live model catalogue used by the Settings dropdowns | OpenRouter public catalogue |
| `OPENROUTER_API_KEY` | OpenRouter key; overrides stored key | unset |
| `GEMINI_API_KEY`, `GOOGLE_API_KEY` | Gemini key; override stored key | unset |

Additional tuning defaults live in `gangof8/config.py`. Prefer the Settings UI
for routine seat, model, role, budget, and interface configuration.

## Data and audit trail

With the default `GANGOF8_DATA`, persistent state lives under `data/`:

```text
data/
  gangof8.db                 SQLite session and goal state (WAL mode)
  sessions/<session>.jsonl   Append-only event trail per session
  settings.json              Non-secret editable settings
  secrets.json               Locally stored API keys
  workspaces.json            Registered workspaces and active selection
  uploads/                   Uploaded source material
  goal-workspaces/<goal>/    Persistent shared goal staging
```

`secrets.json` is a local convenience store, not an operating-system vault.
Keep the data directory private. Environment variables are preferable for
managed or automated environments.

Session and goal worker leases protect persisted state from stale background
threads. JSONL logs record model calls, contributions, drops, skill requests,
approvals, input requests, candidate selection, goal transitions, cancellation,
and recovery events.

## Local-only security model

The service can browse local folders, reveal locally stored keys, and ask the
operating system to open delivered files. It therefore binds to loopback by
default and rejects non-local requests.

Other websites open in your browser share this machine's address, so they are
refused separately. The dashboard answers only at `127.0.0.1` or `localhost`,
and a request another site makes on your behalf gets a 403. Ordinary links to
the dashboard work; embedding it in another page does not. Scripts and `curl`
are unaffected.

The button beside a written file opens documents, web pages, images and media.
Anything else, including scripts and programs, is shown in its folder instead,
because opening it could run it.

Binding to a non-loopback host requires both `--allow-remote` and
`GANGOF8_ALLOW_REMOTE=1`; with only one of them `serve` refuses or stays local.
Only do this behind authenticated access. Even when
remote serving is enabled, other websites are still refused, and revealing a key
or opening a local file still requires a request from this machine to
`127.0.0.1` or `localhost`. The API itself does not add user authentication.

## Performance design

Gang of 8 reduces wall-clock time without silently shrinking the configured
council:

- local CLI and API calls have separate concurrency limits;
- ordinary panel seats fan out concurrently;
- sibling specialist delegations fan out concurrently;
- candidate smoke checks run concurrently;
- blind judging uses parallel waves with a unanimous early stop;
- build artifacts use deterministic summaries instead of another model call
  where possible;
- existing-file revisions use compact surgical edits rather than seven full
  rewrites;
- build-team goals eliminate duplicate whole-solution candidate generation;
- multi-output packages fan exact paths across enabled authors concurrently,
  with semantic package-only prompts and no response-size heuristics;
- all hard-dependency-ready work packages run concurrently;
- contract-linked modules defer only their premature standalone runtime probe,
  while integration owns the assembled runtime check;
- explicit release manifests keep internal staging files out of delivery; and
- quoted/backticked protocol filenames are canonicalized at parse and execution
  boundaries, preventing presentation punctuation from becoming path bytes;
- semantic release checks run only once after deterministic selection or final
  package assembly, preserving author parallelism; and
- source staging skips generated/vendor trees that add copy time but not useful
  implementation context.

The service background worker pool is wider than the provider limits so a
waiting goal package does not block unrelated ready work. Provider-specific
semaphores remain the actual resource controls.

## Troubleshooting

### I only see four council members

Inspect the seven checkboxes in the dashboard header, or open Settings for model
details. An OpenRouter seat needs both an API key and its enabled toggle. A
disabled or unavailable seat will not appear in a new run, and disabled role
holders are reassigned to enabled models. Roster changes do not alter a session
that has already started.

For an ordinary task, every configured available seat should be convened. For
a `/goal`, the center session has one accountable package owner by design. The
Build team card shows every package, owner, state, hard blocker, and non-blocking
contract link. Several package sessions should show `running` together when the
graph permits it.

### A model is taking a long time after reading a file

Start a new session after updating/restarting the app. Model calls have no
coordinator hard deadline by default. The dashboard checks in after five
minutes; keep waiting, stop only that model, or cancel the run. A positive
environment override can opt into a compliance limit. Operator cancellation
still terminates an in-flight CLI process immediately.

### I am being asked to approve every output file

Use a new `/goal` for a multi-file build. Current build-team goals stage package
outputs without promotion and present one final batch approval. Ordinary
sessions still use their own governed `promote` action, and legacy goals retain
the delivery semantics with which they were created. Functional code execution
can still require a separate safety approval even when file promotion is
batched.

### An approval came back after I approved it

The file changed between the diff you saw and the delivery. The new card shows the
current difference; nothing was overwritten.

### A goal is paused after a restart

This now means the interrupted work depended on an operating-system model
subprocess that cannot be reconstructed. Terminal package results, verified
release reviews, and dependency-ready work resume automatically without paying
for completed model work again. A God-mode goal interrupted mid-package is
rescheduled on its own (`last_error` says "resumed automatically"). If no durable
transition exists, the service parks the goal rather than pretending it is still
running. Read `last_error`, inspect completed package/staging state, and use
Resume.

### A goal is paused with "frontier release verifier unavailable"

Every seat that could review the release was out of quota or offline, so the
batch was not judged. Nothing was rejected. When a seat is back, choose
**Retry verifier** (or `POST /goals/{id}/recover` with
`{"strategy": "retry_verifier"}`).

### The Gemini seat cannot log in

The old `gemini` CLI no longer serves personal accounts. Install the
Antigravity CLI, sign in, and check `agy models`. Until then the seat uses the
Gemini API key if one is set, and each such call is billed.

### A final batch fails because the target changed

The destination no longer matches the baseline reviewed in the aggregate diff.
Inspect the external changes, reconcile them with staging, and resume to create
a fresh review. The app will not overwrite drift silently.

### The dashboard will not start

Check whether port 8790 is already occupied, then run:

```powershell
Get-NetTCPConnection -LocalPort 8790 -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe cli.py serve --backend cli
```

Use `/health` and `/diagnostics` to distinguish a server problem from a missing
or unauthenticated model CLI.

## Development and verification

Run the local checks from the repository root:

```powershell
.\.venv\Scripts\python.exe -m ruff check gangof8 tests
.\.venv\Scripts\python.exe -m pytest tests -q
node --check gangof8\static\dashboard-utils.js
node --check gangof8\static\app.js
```

The current suite covers orchestration, governance, workspaces, settings,
uploads, cancellation, panel access, best-of-N selection, artifact validation,
test repair, throughput, hard versus contract-only package scheduling,
final-batch approval, destination drift, rollback, and restart/lease recovery.
The most recent full local verification count is reported with each completed
change.

## Repository map

```text
cli.py                         Command-line entry point
gangof8/main.py                FastAPI service and dashboard routes
gangof8/service.py             Service wiring, background work, goals, recovery
gangof8/checkpoints.py         Immutable SHA-256 blob/checkpoint manifests
gangof8/recovery.py            Causal faults, bounded repairs, no-progress stops
gangof8/workbench.py           Outcome contracts, playbooks, evaluations, steering, artifact manifests
gangof8/loop.py                Deliberation, delegation, selection, repair
gangof8/goals.py               Goal planning, persistence, package contracts
gangof8/skills.py              Governed file/web/test/delivery operations
gangof8/governance.py          Approval policy and action authorization
gangof8/models.py              Persisted domain models
gangof8/settings.py            Settings/profile schema, persistence, migration
gangof8/default-settings.json  Portable new-install/default council profile
gangof8/logstore.py            SQLite sessions and JSONL audit logs
gangof8/adapters/              Mock, local CLI, and OpenRouter adapters
gangof8/static/                Dashboard HTML, CSS, JavaScript, and images
tests/                         Automated test suite
scripts/                       Session/contribution inspection helpers
ARCHITECTURE.md                System architecture notes
DESIGN.md                      Product and protocol design
DEVELOPMENT.md                 Short contributor setup guide
```

## Known boundaries

- Multi-model output is not automatically correct. The audit trail, execution
  checks, dissent, and approval gates make errors more visible; they do not
  remove the need for human judgment.
- External CLIs and APIs can fail, hang, rate-limit, change model identifiers,
  or require renewed authentication.
- A timed-out ordinary non-frontier panel seat is not silently replaced with an
  unconfigured model. A required frontier author cannot be bypassed at all.
- A build-team goal is only as good as its package decomposition, contracts,
  and acceptance checks. Review the generated package graph on important work.
- Rollback protection cannot guarantee atomic replacement across multiple
  ordinary filesystem files.
- Functional test execution remains approval-gated and time/output bounded.
- Old persisted goals are not automatically migrated into a different workflow
  halfway through execution.

For deeper implementation context, see [ARCHITECTURE.md](ARCHITECTURE.md),
[DESIGN.md](DESIGN.md), and [DEVELOPMENT.md](DEVELOPMENT.md).

## Copyright

Copyright © 2026 DigitalGods. All rights reserved.

Gang of 8 is **source-available, not open source**. Viewing the code, running an
unmodified copy for personal evaluation, and quoting short excerpts with
attribution are permitted. Use, modification, redistribution, and derivative
works are not, absent a separate written agreement.

See [LICENSE](LICENSE) for the full terms — including the contribution
assignment clause that applies to any pull request.
