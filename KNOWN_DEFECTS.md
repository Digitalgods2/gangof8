# Gang of Eight — Confirmed Defects

## December 8 safety assessment

Places where model-written code, a model seat or another website reached further
than the governance boundary allows, none of them needing an approval.

- **GO8-036 - The smoke test runs model-written JavaScript unconfined**
  - Status: fixed on 2026-12-08.
  - `smoke.py` ran the script in plain Node with the coordinator's environment.
    It could read and write files, start programs, stop other processes, read
    API keys and call the local approval API.
  - Resolution: Node's permission mode, an empty environment, and a harness
    that refuses every Node built-in module. A Node older than 25 cannot block
    the network, so there the check is skipped rather than run unconfined.

- **GO8-037 - A static check can execute code from the checked folder**
  - Status: fixed on 2026-12-08.
  - `node --check` resolved the program path the model typed (GO8-024 fixed
    only the approved commands), and `python -m py_compile` imported a
    `py_compile.py` from the checked folder.
  - Resolution: node resolves by name on PATH; Python runs isolated (`-I`).

- **GO8-038 - The Claude seat loads the user's own Claude Code setup**
  - Status: fixed on 2026-12-08.
  - `--tools ""` removes only built-in tools, so hooks, skills and connectors
    still loaded, adding about 100k tokens to a one-word call.
  - Resolution: the seat runs with `--safe-mode --no-session-persistence`.

- **GO8-039 - The Codex seat loads the user's own Codex setup**
  - Status: fixed on 2026-12-08.
  - A personal config with an automatic approval reviewer let a live
    `--sandbox read-only` seat write outside its sandbox. The seat was also
    offered account connectors, computer control and sub-agents.
  - Resolution: the seat ignores the user's config, never escalates, and has
    connectors, plugins, hooks, skills, web search and sub-agents off. Only the
    model, reasoning effort and Windows sandbox mode carry over. A seat given no
    folder to work on has no shell.
  - Remaining: a seat reviewing or authoring in a folder can still read files
    elsewhere on the disk, because Codex's sandbox restricts writes, not reads.

- **GO8-040 - Any website open in the browser can use the local API**
  - Status: fixed on 2026-12-08.
  - Only the client address was checked, and every page in the user's browser
    shares it. Another site could empty the active workspace with one POST,
    frame the dashboard, or read a stored key through DNS rebinding.
  - Resolution: the Host must be a loopback name unless remote mode is on, and
    requests made by another site are refused in both modes. Key reveal is a
    POST and, like opening a file, always needs a loopback Host.

- **GO8-041 - `web_fetch` can be steered into internal services**
  - Status: fixed on 2026-12-08.
  - Only the first URL was checked. A redirect, a percent-encoded address or a
    name that changed address after the check reached services on this machine.
  - Resolution: every redirect is checked, and so is the address actually
    connected to, before a request is sent. Shared (VPN) ranges are refused too.
  - Remaining: behind a configured proxy the proxy makes the connection, so only
    the URL checks apply.

- **GO8-042 - Model-written text can run script in the dashboard**
  - Status: fixed on 2026-12-08.
  - `esc()` left quotes alone, so a package title placed in `title="..."` could
    add an event handler with full access to the local API.
  - Resolution: `esc()` escapes quotes as well, which covers every attribute.

- **GO8-043 - The open-file button runs generated scripts**
  - Status: fixed on 2026-12-08.
  - Every written file was handed to the OS default action, which runs a `.bat`.
  - Resolution: only a fixed list of document, web, image and media types is
    opened. Any other file is shown in its folder.

- **GO8-044 - One switch is enough to turn on remote mode**
  - Status: fixed on 2026-12-08.
  - The docs required `--allow-remote` and `GANGOF8_ALLOW_REMOTE=1`, but the flag
    set the variable itself and the variable worked without the flag.
  - Resolution: `serve` refuses the flag alone. With the variable alone it stays
    local and says so.
  - Remaining: remote mode still has no login of its own.

- **GO8-045 - The model that wrote a result can review it**
  - Status: fixed on 2026-12-08.
  - The reviewer avoided only the lead. A delegated author, a best-of-N winner or
    the seat that composed the answer could check its own work. A release with no
    Claude or Codex on the panel shipped with the review skipped. An answer that
    finished after a question to the user was never reviewed.
  - Resolution: every write, edit and answer records who wrote it, and no author
    reviews it. A seat that gives no verdict is replaced by the next one. A result
    nobody checked says so.

- **GO8-046 - Failed runs are recorded as succeeded**
  - Status: fixed on 2026-12-08.
  - This covered builds whose own tests failed, runs where every model failed, and
    leftover fragments. Only the last test command counted.
  - Resolution: the outcome is `failed_verification`, `failed` or `partial`, and
    every current test command has to pass before delivery.

- **GO8-047 - Saved files are cut short and deletions are lost**
  - Status: fixed on 2026-12-08.
  - A line such as `build:` in a Compose file or Makefile ended the file or ran as
    a command. An edit with an empty replacement was dropped.
  - Resolution: only `END_ARTIFACT` ends a file that has one, text inside a file is
    never a command, and an empty replacement deletes.

- **GO8-048 - Python tests cannot run**
  - Status: fixed on 2026-12-08.
  - `python -m pytest` was refused and plain `pytest` was not on the path.
  - Resolution: both run on the app's own Python and see approved installs. A
    missing pytest is reported as "could not run", not as a test failure.

- **GO8-049 - Attachments are cut short and change the task type**
  - Status: fixed on 2026-12-08.
  - Text past 20,000 characters was dropped without a word. Words and filenames
    inside an attachment turned a question about it into a coding task, which then
    failed for writing no file.
  - Resolution: the rest is readable in parts, and unread parts are listed. What
    the user wants is read from their own words.

- **GO8-050 - Follow-ups on finished builds reach no model**
  - Status: fixed on 2026-12-08.
  - A finished goal grants no more calls, so every seat was refused.
  - Resolution: the follow-up uses its own budget.

- **GO8-051 - Judges vote for themselves and ties reward length**
  - Status: fixed on 2026-12-08.
  - Resolution: with three or more candidates a judge's score and vote for its own
    file are left out. Judges read the candidates in different orders. A tie is
    settled by a content hash.

- **GO8-052 - A sentence becomes the name of the PDF**
  - Status: fixed on 2026-12-08.
  - "Create a report about dogs and save it as dogs.pdf" asked for a file with that
    whole sentence as its name, so the build could not succeed.
  - Resolution: only a quoted or title-case name may contain spaces.

- **GO8-053 - Some model calls are invisible**
  - Status: fixed on 2026-12-08.
  - Enhance called a model without naming it or leaving a visible record. Auto
    routing sent the request text to JEV without saying so in the composer. Ordinary
    runs had no spending card, and a council run named one active model at a time.
  - Resolution: every call goes into `data/usage.db` and is shown. Enhance names its
    model before the click, and Auto says what it sends and where.

- **GO8-054 - Reported usage is thrown away**
  - Status: fixed on 2026-12-08.
  - Claude, Codex and Gemini usage was replaced by answer length / 4, which left out
    the prompt.
  - Resolution: the provider's figures are kept, for failed calls too. A cost is
    shown only when the provider gave one.

- **GO8-055 - The automatic web search sends attachment text**
  - Status: fixed on 2026-12-08.
  - The query was the whole task, attached documents included.
  - Resolution: only the user's own words are sent, and a task with an attachment is
    searched only when it asks for research.

- **GO8-056 - A restart can strand a build**
  - Status: fixed on 2026-12-08.
  - Only the first interrupted package was processed, so a build with two stayed
    `draining`, which neither Resume nor Recover accepts. A lease left by the stopped
    process blocked both too, and a final review redone at startup was never saved.
  - Resolution: every interrupted package is processed, the old lease is dropped, and
    the review's result is saved. One unreadable build no longer stops the others from
    recovering, and work that only waits for the user is left as it was.

- **GO8-057 - Packages that finish together overwrite each other**
  - Status: fixed on 2026-12-08.
  - A completion gave up after two seconds behind another one, losing a paid package.
    Starting and finishing packages saved whole copies of the build over each other,
    a late save could undo a cancel, and two workers could claim the same session.
  - Resolution: one writer at a time per build, and every check-then-write on a lease
    or an epoch is one database transaction.

- **GO8-058 - Stopping a model stops the server on macOS and Linux**
  - Status: fixed on 2026-12-08.
  - The whole process group was killed, and the server belongs to it.
  - Resolution: only the processes the call itself started are killed.

- **GO8-059 - A bad setting stops the app from starting**
  - Status: fixed on 2026-12-08.
  - Settings were saved first and checked when applied.
  - Resolution: they are checked first and written in one step. A bad value already in
    `settings.json` is ignored with a warning; the other settings stay.

- **GO8-060 - An approved file can overwrite a newer one**
  - Status: fixed on 2026-12-08.
  - A single-file delivery never checked that the file was still the one in the
    approved diff, and wrote in place, so a failure left half a file.
  - Resolution: a changed file is asked about again, with the new diff, also after
    "approve all". The file is replaced in one step.

- **GO8-061 - A waiting approval disappears behind 100 newer sessions**
  - Status: fixed on 2026-12-08.
  - Approvals and questions were looked for in the dashboard's first 100 sessions
    only. Separately, every refresh parsed every stored session again.
  - Resolution: they are found at any age, and a finished session is parsed once.

- **GO8-062 - Launching or stopping can kill the wrong thing**
  - Status: fixed on 2026-12-08.
  - The three windowless launchers killed whatever used port 8790, including a Gang of
    8 in the middle of a run. The stop scripts killed any program on that port, and
    left running models working.
  - Resolution: launching opens the running dashboard. Stopping stops only Gang of 8,
    together with the models it started.

- **GO8-063 - The test suite works on the developer's own data**
  - Status: fixed on 2026-12-08.
  - Importing the app starts recovery and cleanup, on the real `data/` folder.
  - Resolution: the tests point every data folder at a temporary one first.

- **GO8-064 - The dashboard is unusable on a narrow screen**
  - Status: fixed on 2026-12-08.
  - The message box was missing, the open session was out of view and the page
    scrolled sideways.
  - Resolution: one column up to 900 px, with the open session on top and the message
    box at the bottom edge.

- **GO8-065 - A refused action looks like nothing happened**
  - Status: fixed on 2026-12-08.
  - Approving, denying, answering, cancelling and deleting ignored the server's
    refusal. A second click could also turn an approval into a denial, or back.
  - Resolution: the reason is shown, and a decision is taken once.

- **GO8-066 - The dashboard loses the user's place**
  - Status: fixed on 2026-12-08.
  - A package opened during a build was replaced by the active one at the next
    refresh. Notes, replies and files typed for one session appeared in the next one,
    from where they could be sent to the wrong run.
  - Resolution: an opened package stays open, and unsent text belongs to its session.

- **GO8-067 - Parts of the dashboard need a mouse or a guess**
  - Status: fixed on 2026-12-08.
  - Help opened underneath the page, session rows were unreachable by keyboard, and
    dialogs ignored Escape. A fresh install showed seven ticked seats without saying
    which could answer, and several buttons were icons or abbreviations.
  - Resolution: all of these work from the keyboard, a seat says "not installed" or
    "needs a key", and the buttons say what they do.

- **GO8-068 - A long pasted text starts a build team**
  - Status: fixed on 2026-12-08.
  - Any message over 1,600 characters with words like "create" and "project" in it
    was routed to a planned build when JEV was off or unavailable. "Summarize this
    email" followed by the email was enough.
  - Resolution: length alone no longer counts, and a request about pasted text takes
    the Focused route.
- **GO8-069 - Every folder review must discuss markets and revenue**
  - Status: fixed on 2026-12-08.
  - A request such as "review each subfolder for security problems" was planned with
    a business template, and refused without MARKET and MONETIZATION fields.
  - Resolution: those fields are asked for only when the request is about them, and
    the check reads the fields from the instructions the author was given.
- **GO8-070 - The folder browser builds Windows paths on macOS and Linux**
  - Status: fixed on 2026-12-08.
  - The path bar and New folder joined names with a backslash.
- **GO8-071 - The documentation says a new install uses the free mock models**
  - Status: fixed on 2026-12-08.
  - A new install uses the real models. The README and the command-line help said
    otherwise, and several other documented defaults were out of date.

## September 18 Escoffier PDF benchmark

The live benchmark (goal `g_05c762d2`, God mode, full council, Planned build)
released a verified 112-page PDF only after the defects below were fixed in
`b53fa7d`. Most share one shape: a rule existed but never reached the path
that needed it.

- **GO8-016 - Hot-standby failover never executes the standby**
  - Status: fixed on 2026-09-18.
  - After the primary build failed, `_try_next_candidate` swapped in Kimi's
    standby but re-armed the source write and BUILD as `captured`, a status
    `_execute_actions` skips. The standby never ran, and the failed producer
    was not sealed because its write was no longer `executed`.
  - Resolution: failover re-arms both as `proposed`; a prior approval still
    matches by action id.

- **GO8-017 - A complete repair in a `BEGIN ARTIFACT` envelope is discarded**
  - Status: fixed on 2026-09-18.
  - The recovery supervisor returned a 45KB generator as `BEGIN ARTIFACT
    <path>` ... `END ARTIFACT`. Only the BUILD line parsed, so the unchanged
    broken producer ran again. The repair prompt never showed the envelope.
  - Resolution: the parser accepts the upper-case variant with a space-free
    path; the repair prompt spells out `ARTIFACT:` / `END_ARTIFACT` and the
    surgical `EDIT` form.

- **GO8-018 - Owner retries receive the symptom, not the cause**
  - Status: fixed on 2026-09-18.
  - Recovery fingerprinted the causal `build_command_failed` record, but the
    owner's RETRY CORRECTION said only "no .pdf file was produced".
  - Resolution: the correction leads with up to two distinct causal records
    (traceback tail kept), then the symptom.

- **GO8-019 - Sealed failed producers are never restored (GO8-007 gap)**
  - Status: fixed on 2026-09-18.
  - `_preserve_failed_producer` sealed the bytes, but nothing materialized
    them. Every retry got an empty working set and re-authored an ~80KB
    generator from scratch.
  - Resolution: `_restore_failed_producer` copies the checkpoint into the new
    session sandbox; the correction names it as the unverified repair baseline.

- **GO8-020 - A restart loses the in-flight attempt and parks God mode**
  - Status: fixed on 2026-09-18.
  - A restart reconciled the package as cancelled: its producer and latest
    failure were dropped, and even a God-mode goal paused for manual resume.
  - Resolution: the cancelled branch preserves producer and failure; a
    restart-interrupted God-mode goal is rescheduled automatically.

- **GO8-021 - Session cancel leaves the real CLI running (665 s cancel)**
  - Status: fixed on 2026-09-18.
  - `_kill_procs` used `Popen.kill()`, which stops only the Windows `.cmd`
    launcher; the agent kept stdout open and `communicate()` blocked until it
    finished. Reproduced: still blocked after 45 s.
  - Resolution: session cancel uses `kill_tree`, like per-call cancel (0.7 s).

- **GO8-022 - A supervisor DELEGATE is ignored**
  - Status: fixed on 2026-09-18.
  - A supervisor that delegated a precise fix to the owner also echoed a BUILD
    line, so its reply was accepted as the repair and the delegation dropped;
    the named delegate was also cleared before its turn.
  - Resolution: a DELEGATE with no source change hands off, and the delegate
    is kept until its turn.

- **GO8-023 - Build repairs see a truncated producer and cannot EDIT**
  - Status: fixed on 2026-09-18.
  - The repair prompt cut the producer at 40KB (plus a duplicate scratch copy),
    so CLI seats without file tools saw half the generator; EDIT proposals were
    discarded.
  - Resolution: the complete latest producer is sent once (cap
    `GANGOF8_REPAIR_PRODUCER_MAX_CHARS`, labelled when exceeded) and EDIT is
    accepted.

- **GO8-024 - The approved interpreter is refused when quoted or `.exe`**
  - Status: fixed on 2026-09-18.
  - Build evidence prints `'C:\...\python.exe'`; a repair echoed it and the
    command check rejected it. Approved tools given as a full path also ran the
    typed path.
  - Resolution: one matching outer quote is stripped and `.exe` normalized;
    approved tools always resolve by name on PATH.

- **GO8-025 - Advisory release defects block a verified release**
  - Status: fixed on 2026-09-18.
  - A reviewer passed every check and ended `VERDICT: PASS` with two defects
    it labelled NON-BLOCKING and COSMETIC; every DEFECT was parsed as blocking
    and the PDF was sent back for a full rewrite.
  - Resolution: under a PASS with all checks passing, defects are advisory
    unless labelled BLOCKING; labelled advisory defects never block. The
    prompt asks reviewers to label severity.

- **GO8-026 - Release-review findings never reach the owner**
  - Status: fixed on 2026-09-18.
  - A rejected release reopened the owner with only "frontier final-batch
    verification failed".
  - Resolution: the retry text carries the reviewer's blocking findings.

- **GO8-027 - Operator `retry_verifier` strands a reopened package**
  - Status: fixed on 2026-09-18.
  - When the re-run review reopened the producer, the recover path never
    scheduled it; the goal sat `running` with no worker for 30 minutes.
  - Resolution: the recover path starts pending packages like `resume_goal`.

- **GO8-028 - A quota-exhausted release verifier fails the goal**
  - Status: fixed on 2026-09-18.
  - "You've hit your session limit" was not classified as quota, the only
    independent frontier seat was retried three times, and the God-mode goal
    failed while other seats were idle.
  - Resolution: the wording is classified as quota; a dead seat is tried once;
    the release falls back to any enabled non-author seat; a batch nobody can
    review pauses instead of failing.

- **GO8-029 - Document briefs never auto-route to Planned build**
  - Status: fixed on 2026-09-18.
  - "compile a ... PDF of 100 ... recipes" stayed focused: only software verbs
    counted as an action and a PDF was not treated as a delivered file.
  - Resolution: compile/produce/generate/assemble and named document formats
    count; a measurable quantity is still required.

- **GO8-030 - The release fallback never reaches seats off the panel**
  - Status: fixed on 2026-09-18.
  - Benchmark item 7 (goal `g_78f2c0bf`): the GO8-028 fallback drew only from
    the panel, which is `[claude, codex]` in duo mode. With Claude at its
    session limit and Codex the author, a healthy registered Gemini, which had
    just reviewed the package, was never asked, and the release paused.
  - Resolution: the fallback draws from every registered (enabled) seat, as
    the deliverable review already did; the regression test uses the duo panel.

- **GO8-031 - No deterministic check of index order; a misordered index shipped**
  - Status: fixed on 2026-09-18.
  - The released Escoffier PDF lists Béarnaise and Béchamel after Braised Ham
    (a raw code-point sort); two model reviewers passed it. Only a reviewer
    could have caught item 7's index sorted on the French title.
  - Resolution: `contract.index_order` checks a PDF's alphabetical index
    (letter headings ascending, entries under their letter, entries in order,
    word-by-word or letter-by-letter, accent-folded). It runs when the contract
    or the document calls the index alphabetical, and ignores a category index.

- **GO8-032 - The mother-sauce order check uses a fixed order and prose**
  - Status: fixed on 2026-09-18.
  - The required order was hard-coded, so a contract naming all five would
    reject Escoffier's own order (tomato before hollandaise), and the first
    mention anywhere counted, so an introduction's "stocks, veloutés" came
    first.
  - Resolution: the order is the one the contract names them in, measured from
    the first mention of the first sauce.

- **GO8-033 - "agree" with nothing pending blames the user's choice**
  - Status: fixed on 2026-09-18.
  - With nothing waiting, the refusal said the acknowledgment "does not
    identify exactly one pending action", as if one had to be picked.
  - Resolution: separate messages for nothing waiting and several waiting.

- **GO8-034 - "Source" code triggers the sourced-research gate**
  - Status: fixed on 2026-09-18.
  - Session `s_20260918_dd7ff479`, a read-only review of local apps, said
    "read enough of the source to explain what the app does". The bare word
    matched the research trigger, the web lookup found no citations, and the
    run stopped before any model wrote the report. The stop was reported as
    "a required frontier implementation did not complete".
  - Resolution: only the citation sense of "source" counts (sources cited,
    reputable/external sources, source-backed); a research stop is reported
    as such, with its own next step.

- **GO8-035 - A two-seat frontier leaves no release checker**
  - Status: fixed on 2026-09-18.
  - Session `s_20260918_24cb2147` (Council, seven seats): six reports were
    written and judged, Codex won, and Claude chaired. The final check must
    come from a frontier seat that is neither, and the frontier is only Claude
    and Codex, so the run failed with "no independent frontier release engineer
    remained" while Gemini, which had just judged, was idle. The chair's 18
    fixes to the winner were lost with it. Same shape as GO8-030.
  - Resolution: when no frontier seat remains, any other seat that worked in
    the run checks the release (`release_verifier_fallback`). The failure text
    now states the actual reason instead of "a required frontier
    implementation did not complete".

## August 24 goal-release reconciliation incident

- **GO8-014 - A completed council session is labeled as a successful goal**
  - Status: fixed on 2026-08-24.
  - Session `s_20260824_479b9eaf` completed its model work while parent goal
    `g_f333455f` had not completed its release transaction. The detail panel
    nevertheless said “This run finished successfully.”
  - Resolution: dashboard status is derived from both lifecycles. A goal-linked
    turn is called successful only when the parent goal is `completed` and its
    verified release is `released`; council completion and delivery are shown
    separately.

- **GO8-015 - God mode releases before its durable goal link exists**
  - Status: fixed on 2026-08-24.
  - The package build and release review passed, but synchronous God-mode
    approval called final promotion before `release_session_id` was persisted.
    Reloading the stale goal raised `final-batch release state is incomplete`,
    and the exception handler left the goal falsely running with no worker.
  - Resolution: release linkage and phase are persisted before verification and
    authorization; auto-release operates on the linked leased goal. A verified
    interrupted release resumes its deterministic promotion without another
    reviewer call. Coordinator transition exceptions receive one bounded replay
    and then become an explicit paused/failed state.

## August 24 verified-PDF incident

- **GO8-009 - Markdown PASS is parsed as artifact failure**
  - Status: fixed in the working tree on 2026-08-24.
  - A reviewer returned `**CHECK R1: PASS**` and `**VERDICT: PASS**`; closing
    emphasis made every check unparsable and the controller invented a failure.
  - Resolution: one canonical criterion set, Markdown-tolerant parsing, and a
    typed protocol-invalid state that cannot change artifact validity.

- **GO8-010 - Semantic review destroys an objectively verified package**
  - Status: fixed in the working tree on 2026-08-24.
  - Resolution: immutable content-addressed checkpoints remain active during
    review and repair. Only a typed blocking defect mapped to a producing source
    may open a repair branch.

- **GO8-011 - Repair replays Full Council and exceeds the goal budget**
  - Status: fixed in the working tree on 2026-08-24.
  - Resolution: participation is baseline-scoped and reused on targeted repair;
    every physical dispatch reserves budget atomically before provider contact.

- **GO8-012 - Failed producer overwrites the last-good stage**
  - Status: fixed in the working tree on 2026-08-24.
  - Resolution: failed candidates are sealed separately; staging is never the
    canonical checkpoint and a repair cannot replace verified bytes before it
    passes objective validation.

- **GO8-013 - Model response order runs BUILD before source creation**
  - Status: fixed in the working tree on 2026-08-24.
  - Resolution: the coordinator executes a stable source-to-stage-to-install-to-
    build-to-validate-to-release dependency order.

## Recovery and collaboration

- **GO8-001 — Collaboration context resolution stops too early**
  - Status: fixed in the working tree on 2026-08-23.
  - Confirmed in session `s_20260823_15d2374f` on 2026-08-23.
  - Gemini requested another safe project search after receiving a search result. The collaboration path resolved only one request, then treated the next `SKILL:` request as a malformed final review. An identical retry repeated the failure.
  - Required behavior: continue resolving successive authorized context requests until the model returns the required final review, reaches a bounded tool-iteration limit, or produces a genuine error. A context request is an intermediate state, not a protocol failure.

- **GO8-002 — Empty-final OpenRouter recovery is a blind identical retry**
  - Status: fixed in the working tree on 2026-08-23.
  - Confirmed for Qwen in session `s_20260823_15d2374f` on 2026-08-23.
  - OpenRouter streamed extensive reasoning but returned no final `content`. The application discarded the reasoning and repeated the same model/prompt without adapting the response budget, prompting, or provider/model route.
  - Required behavior: record the provider finish reason, distinguish reasoning-only exhaustion from a genuinely empty response, and retry with an adaptive final-answer constraint or healthy fallback route.

- **GO8-003 — Primary build failure is hidden by a secondary missing-output error**
  - Status: fixed in the working tree on 2026-08-23.
  - Confirmed in session `s_20260823_15d2374f`: the producer invoked a nonexistent local Python source, but the durable record emphasized only the absent PDF.
  - Resolution: build, test, and dependency-install failures are recorded immediately with command evidence; recovery prefers the causal execution record over downstream symptoms.

- **GO8-004 — Repair retries the same owner without executable evidence**
  - Status: fixed in the working tree on 2026-08-23.
  - Confirmed when Codex was called for repair under a non-authoring role and timed out after 1,800 seconds without producing replacement source.
  - Resolution: a bounded recovery supervisor receives the exact causal failure, may repair directly or delegate, and reseats work to distinct healthy agents. Identical prior attempts are rejected across the full repair history.

- **GO8-005 — Reviews create apparent redundancy but no executable fallback**
  - Status: fixed in the working tree on 2026-08-23.
  - Five peers reviewed one unexecuted producer; none produced an independent buildable alternative.
  - Resolution: the implementation-lens council seat emits a complete hot-standby
    candidate during its already-required participation call. The coordinator
    retains ranked candidates and can execute the next candidate without buying
    a separate speculative shadow-producer call.

- **GO8-006 — Research has a single-provider failure point**
  - Status: fixed in the working tree on 2026-08-23.
  - Gemini/Google web lookup failures, including transient DNS failures, could terminate the goal despite already retrieved evidence or an available public provider.
  - Resolution: verified research is cached and reused; transient errors are recoverable; public web search is a bounded provider fallback with auditable source URLs.

- **GO8-007 — Goal recovery restarts without the failed producer**
  - Status: fixed in the working tree on 2026-08-23.
  - Resolution: exact failed producer bytes and hashes are sealed in a separate,
    explicitly unverified candidate checkpoint for the next owner. Failed bytes
    never overwrite staging or the active verified checkpoint.

- **GO8-008 — Council seats have no persistent operating instructions or memory**
  - Status: fixed in the working tree on 2026-08-23.
  - Resolution: all eight council identities have packaged `AGENT.md` and `MEMORY.md` profiles. Runtime copies are seeded under `data/seats/<seat>/` and injected into every registry call; verified recovery lessons append to seat memory.
