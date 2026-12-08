# Gang of 8

![Gang of 8](gangof8/static/gangof8-text.png)

Gang of 8 runs several AI models on your own computer as one team. One model does
the work, another checks it, and more join in when a job needs them. The app, not
the models, writes the files, runs the checks and asks for your approval, and it
keeps a record of every step.

You can use any mix of seven seats: Claude, Codex and Gemini through their own
command-line programs, and DeepSeek, GLM, Qwen and Kimi through OpenRouter.

Version `0.1.0`, under active development. It is a desktop service for one person,
not a hosted service.

## Quick start

You need Python 3.12 or later and a modern browser. Node.js 25 or newer (26 LTS
recommended) is needed to check generated JavaScript; without it those checks are
skipped.

**1. Install**

```powershell
# Windows
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

```bash
# macOS and Linux
python3.12 -m venv .venv
.venv/bin/python -m pip install -e .
```

**2. Try it for free.** This uses pretend models, works offline and costs nothing:

```powershell
.\.venv\Scripts\python.exe cli.py serve --backend mock
```

Open [http://127.0.0.1:8790/](http://127.0.0.1:8790/). On macOS and Linux the
program is `.venv/bin/python`.

**3. Use real models.** Set up at least two, so that one can check the other:

| Seat | What it needs |
|---|---|
| Claude | The `claude` program, signed in |
| Codex | The `codex` program, signed in |
| Gemini | Google's Antigravity program (`agy`), signed in, or a Gemini API key |
| DeepSeek, GLM, Qwen, Kimi | An OpenRouter API key |

The Claude and Codex seats use your login, but not your own connectors, plugins or
hooks.

Then start it with `--backend cli`, or use the launcher:

| | Start | Start without a window | Stop |
|---|---|---|---|
| Windows | `Launch Gang of 8.bat` | `Launch Gang of 8 (no window).vbs` | `Stop Gang of 8.bat` |
| macOS | `Launch Gang of 8.command` | `Launch Gang of 8 (no window).command` | `Stop Gang of 8.command` |
| Linux | `./launch-gangof8.sh` | `./launch-gangof8-background.sh` | `./stop-gangof8.sh` |

The launchers always use real models. So does `serve` on a new install when you
leave out `--backend`.

**4. Check the seats.** The checkboxes at the top of the dashboard switch each model
on or off, and say when one still needs a key or a program. Add API keys under
**Settings → API keys**. Web search needs a Gemini API key, whichever models you use.

## Using it

Type a request and press **Send**. Before anything runs, the app shows how it
understood the request, which way of working it suggests, and how many model calls
to expect. You can change all of it.

| Way of working | What happens | Cost |
|---|---|---|
| Auto | The app picks one of the others | Depends on the choice |
| Focused | One model leads and asks others for help when needed | Lowest |
| Planned build | The job is split into parts, each with one owner, and delivered together | Higher |
| Council | Every enabled model answers, and the answers are combined | One call per model per round |
| Best-of-all | Every enabled model makes a complete version, and the best one wins | Highest |

Council and Best-of-all appear when you tick **Show costlier modes**. To ask for a
planned build directly, start your request with `/goal`:

```text
/goal Overhaul the application in C:\Projects\ExampleApp. Preserve current behavior
and deliver the verified result back to C:\Projects\ExampleApp.
```

**Checks.** Files are tested where that is possible, and a model that did not write
the result reads it before you get it. A result nobody could check says so.

**Approvals.** Models work in their own scratch folders. Writing to your real folders
needs your approval, and you see the differences first. Running generated code needs
approval too. **God mode: approve for me** gives that consent in advance for one run;
checks, limits and cancelling still apply.

**Costs.** The dashboard shows today's total and the cost of each run, including
failed calls. [What a run costs](docs/HOW-IT-WORKS.md#what-a-run-costs) explains
where the numbers come from.

## Safety

Gang of 8 can browse folders, open files and show stored API keys, so it only answers
requests from your own computer and refuses other websites. It has no login. Keys are
stored as plain text in `data/secrets.json`, so keep the `data/` folder private.
See [the security model](docs/REFERENCE.md#local-only-security-model).

Several models agreeing does not make an answer right. Read important results
yourself.

## More

- [How it works](docs/HOW-IT-WORKS.md): routes, builds, checks, recovery, files
- [Reference](docs/REFERENCE.md): commands, HTTP API, settings, stored data
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Development](DEVELOPMENT.md), [architecture](ARCHITECTURE.md),
  [design](DESIGN.md) and [known defects](KNOWN_DEFECTS.md)

## Copyright

Copyright © 2026 DigitalGods. All rights reserved.

Gang of 8 is **source-available, not open source**. Viewing the code, running an
unmodified copy for personal evaluation, and quoting short excerpts with
attribution are permitted. Use, modification, redistribution, and derivative
works are not, absent a separate written agreement.

See [LICENSE](LICENSE) for the full terms — including the contribution
assignment clause that applies to any pull request.
