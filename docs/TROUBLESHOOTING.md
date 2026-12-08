# Troubleshooting

## I only see four council members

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

## A model is taking a long time after reading a file

One model call may take up to 15 minutes. The dashboard checks in after five
minutes; keep waiting, stop only that model, or cancel the run. Stopping ends the
model's program immediately.

## I am being asked to approve every output file

Use a new `/goal` for a multi-file build. Current build-team goals stage package
outputs without promotion and present one final batch approval. Ordinary
sessions still use their own governed `promote` action, and legacy goals retain
the delivery semantics with which they were created. Functional code execution
can still require a separate safety approval even when file promotion is
batched.

## An approval came back after I approved it

The file changed between the diff you saw and the delivery. The new card shows the
current difference; nothing was overwritten.

## A goal is paused after a restart

This now means the interrupted work depended on an operating-system model
subprocess that cannot be reconstructed. Terminal package results, verified
release reviews, and dependency-ready work resume automatically without paying
for completed model work again. A God-mode goal interrupted mid-package is
rescheduled on its own (`last_error` says "resumed automatically"). If no durable
transition exists, the service parks the goal rather than pretending it is still
running. Read `last_error`, inspect completed package/staging state, and use
Resume.

## A goal is paused with "frontier release verifier unavailable"

Every seat that could review the release was out of quota or offline, so the
batch was not judged. Nothing was rejected. When a seat is back, choose
**Retry verifier** (or `POST /goals/{id}/recover` with
`{"strategy": "retry_verifier"}`).

## The Gemini seat cannot log in

The old `gemini` CLI no longer serves personal accounts. Install the
Antigravity CLI, sign in, and check `agy models`. Until then the seat uses the
Gemini API key if one is set, and each such call is billed.

## A final batch fails because the target changed

The destination no longer matches the baseline reviewed in the aggregate diff.
Inspect the external changes, reconcile them with staging, and resume to create
a fresh review. The app will not overwrite drift silently.

## The dashboard will not start

Check whether port 8790 is already occupied, then run:

```powershell
Get-NetTCPConnection -LocalPort 8790 -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe cli.py serve --backend cli
```

Use `/health` and `/diagnostics` to distinguish a server problem from a missing
or unauthenticated model CLI.
