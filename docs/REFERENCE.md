# Reference

Commands, HTTP API, settings and stored data. To get started, read the [README](../README.md).

- [CLI reference](#cli-reference)
- [HTTP API](#http-api)
- [Configuration and environment variables](#configuration-and-environment-variables)
- [Data and audit trail](#data-and-audit-trail)
- [Local-only security model](#local-only-security-model)
- [Repository map](#repository-map)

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
| `GANGOF8_BACKEND` | `mock` or `cli` | the saved setting; a new install uses `cli` |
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
| `GANGOF8_REVIEW` | Independent pre-delivery review: `auto` (every real run), `on` (the mock backend too), `off` | `auto` |
| `GANGOF8_REVIEW_BLOCKS` | A confirmed FAIL refuses delivery | `1` |
| `GANGOF8_REVIEW_CONFIRM` | Require a second, different seat to confirm a FAIL | `1` |
| `GANGOF8_REVIEW_SEAT_ATTEMPTS` | Seats tried before the review is abandoned | `3` |
| `GANGOF8_REVIEW_TIMEOUT` | Review-call deadline | `180` |
| `GANGOF8_REVIEW_FILE_MAX_CHARS` | Bytes of a deliverable shown to the reviewer | `12000` |
| `GANGOF8_INTENT` | Intent pass: `auto`, `on`, `off` — one cheap call that decides what the task MEANS | `auto` |
| `GANGOF8_INTENT_SEAT` | Seat used for the intent pass | first enabled |
| `GANGOF8_INTENT_TIMEOUT` | Intent-pass deadline | `90` |
| `GANGOF8_INTENT_CLARIFY` | Ask the human when intent stays ambiguous | `1` |
| `GANGOF8_INTENT_CLARIFY_CONFIDENCE` | Confidence below which the run asks | `0.7` |
| `GANGOF8_BUILD_TIMEOUT` | `BUILD` command deadline | `600` |
| `GANGOF8_BUILD_OUTPUT_MAX_CHARS` | Build console output kept in the record | `4000` |
| `GANGOF8_INSTALL_TIMEOUT` | `INSTALL` (pip) deadline | `600` |
| `GANGOF8_WEB` | Enable governed web lookups | `1` |
| `GANGOF8_WEB_MODEL` | Model used for Google Search grounding | `gemini-2.5-flash` |
| `GANGOF8_MAX_SESSION_DELEGATIONS` | Delegation fan-out ceiling per session | `12` |
| `GANGOF8_MAX_PARALLEL_SMOKE` | Concurrent headless smoke checks | `4` |
| `GANGOF8_BEST_OF_N_CANDIDATE_RECOVERY_ATTEMPTS` | Same-seat retries for a candidate that produced nothing usable | `1` |
| `GANGOF8_BEST_OF_N_LINKED_CANDIDATE_MAX_BYTES` | Cap on a linked multi-file candidate | `2000000` |
| `GANGOF8_PROMOTE_SHRINK_FRACTION`, `GANGOF8_PROMOTE_SHRINK_MIN_BYTES` | Warn when a promote would shrink an existing file sharply | `0.5`, `1024` |
| `GANGOF8_ASSEMBLY_FAULT_STREAK_LIMIT`, `GANGOF8_ASSEMBLY_FAULT_ESCALATE_AT` | Deterministic-assembly fault tolerance before escalation | `3`, `2` |
| `GANGOF8_RELEASE_VERIFIER_TRANSPORT_RETRIES`, `GANGOF8_RELEASE_VERIFIER_TRANSPORT_BACKOFF` | Retry policy for a release verifier lost to transport errors | `2`, `20` |
| `GANGOF8_MAX_SKILL_REQUESTS` | File/folder/web reads a seat may request per turn (they ride in the same model call; a seat gets up to 6 turns) | `16` |
| `GANGOF8_LIST_DIR_MAX_ENTRIES`, `GANGOF8_LIST_DIR_MAX_CHARS` | Size of one folder listing returned to a seat | `1000`, `12000` |
| `GANGOF8_OVERVIEW_TREE_MAX_CHARS`, `GANGOF8_OVERVIEW_MAX_CHARS` | Folder map, and the whole up-front overview, shown to every seat when a task names a folder | `8000`, `19500` |
| `GANGOF8_PORTFOLIO_OVERVIEW_MAX_CHARS` | Evidence-map limit for reviews spanning several top-level apps | `45000` |
| `GANGOF8_REVISION_SOURCE_MAX_CHARS` | Source bytes shown to a follow-up revision | `80000` |
| `GANGOF8_CLI_SCRATCH_MAX_AGE_HOURS` | Age at which local CLI seat scratch is swept | `6` |
| `GANGOF8_UNGOVERNED_ORPHAN_KEEP` | Ungoverned CLI writes retained for inspection | `10` |
| `GANGOF8_OPENROUTER_ENDPOINT` | OpenRouter address | `https://openrouter.ai/api/v1` |
| `GANGOF8_OPENROUTER_DATA` | Whether OpenRouter may use providers that keep your data: `deny` or `allow` | `deny` |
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
  usage.db                   Tokens and cost of every model call, without prompt text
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

## Repository map

```text
cli.py                         Command-line entry point
gangof8/main.py                FastAPI service and dashboard routes
gangof8/service.py             The one service object: storage, workers, sessions, approvals
gangof8/seat_setup.py          Which models take part, their roles, keys and model lists
gangof8/routing.py             How a request is run, decided before any model works on it
gangof8/followups.py           Replies to a finished run
gangof8/cleanup.py             Removing scratch folders nobody needs
gangof8/goal_planning.py       Planned builds 1: packages and owners
gangof8/goal_packages.py       Planned builds 2: running and accepting one package
gangof8/goal_release.py        Planned builds 3: checking and delivering the whole
gangof8/goal_progress.py       Planned builds 4: progress, cancel, resume, recovery
gangof8/checkpoints.py         Immutable SHA-256 blob/checkpoint manifests
gangof8/recovery.py            Causal faults, bounded repairs, no-progress stops
gangof8/workbench.py           Outcome contracts, playbooks, evaluations, steering, artifact manifests
gangof8/loop.py                One run from request to result
gangof8/agent_calls.py         One model call: limits, budget, record
gangof8/run_context.py         What a run shows the models
gangof8/delegation.py          Help a model asks for during its turn
gangof8/best_of.py             Competing versions: collecting, judging, finishing
gangof8/package_work.py        Writing one package together
gangof8/run_actions.py         Doing what was approved and verifying it
gangof8/peer_review.py         The independent check every result gets
gangof8/usage.py               Tokens and cost of every model call
gangof8/goals.py               Goal prompts, plan parsing, storage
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
