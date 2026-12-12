# Telemetry Hygiene agent

A GitHub Copilot custom agent that reviews code for logging and telemetry problems. It is
read-only: it reports findings and never changes code.

It checks five things, and tags each finding with one of them:

| Tag | What it checks |
| --- | --- |
| C1 trace context | Work that leaves the request (a worker, a queue, an outbound call) can still be tied back to it |
| C2 exception handling | An exception reaches a log or the caller with its stack and cause |
| C3 log quality | A log is structured, names the entity it concerns, has the right level, and does not flood in a loop |
| C4 data leak | No credential, token, personal data or whole payload reaches a log, span, metric or CI output |
| C5 instrumentation | External calls and batch work are visible as a span or a timing |

## What is in this zip

| Path | Needed? | Where it goes |
| --- | --- | --- |
| `agents/telemetry-hygiene.agent.md` | Yes | `%USERPROFILE%\.copilot\agents\` |
| `agents/telemetry-hygiene-auditor.agent.md` | Yes | same folder |
| `agents/telemetry-hygiene-verifier.agent.md` | Yes | same folder |
| `gateway-repo-root/.telemetry-rules.md` | Strongly recommended | The root of your `fcc-cf-gateway-api` clone |
| `optional/telemetry-prefilter.py` | Optional | Anywhere, for example `%USERPROFILE%\.copilot\telemetry-hygiene\` |

On macOS or Linux the agents folder is `~/.copilot/agents/`.

## Install

1. Copy the three files from `agents/` into `%USERPROFILE%\.copilot\agents\`. Create the folder if
   it does not exist.
2. Copy `gateway-repo-root/.telemetry-rules.md` into the root of your gateway clone.
3. In that clone, add this line to `.git\info\exclude`, so the rules file does not show up as an
   untracked file and is not committed by accident:

   ```
   .telemetry-rules.md
   ```

4. Restart Copilot CLI, or reload the VS Code window (`Ctrl+Shift+P`, "Developer: Reload Window").

## Use

**VS Code:** open Copilot Chat and choose "Telemetry Hygiene" in the agent dropdown.

**Copilot CLI:** from the repository, run `copilot --agent telemetry-hygiene`.

Then send one of these:

| Prompt | What it does |
| --- | --- |
| `audit my branch` | Reviews your branch against the default branch. Use it before you push. |
| `staged` or `uncommitted` | Reviews staged or uncommitted changes |
| `scan <path>` | Reviews the code that already exists under a path, for example `scan src/Events/Hyland.ContentFederation.Events.Common` |

A change audit answers with one pass line, or with findings grouped High, Medium and Low. Each
finding has a file and line, the impact, and a fix written in the repository's own idiom.

A scan reports a repeated problem once, with every place it occurs. Scan one directory at a time:
above about 60 files the agent stops and asks before it continues.

## Good to know

- The agent only needs read-only `git` commands (`git diff`, `git ls-files`, `git grep`,
  `git status` and similar). Approve those. If it asks to edit a file, build, or run a script,
  deny it and report that back.
- `.telemetry-rules.md` holds the gateway's conventions. The agent treats it as authoritative.
  Without it the agent works out the conventions from the code on each run, which is less precise.
- Rules in that file tagged `[decided]` were settled on 2026-12-10 and are not in
  `CONTRIBUTING.md` yet. If you disagree with one, raise it so the file can be changed for
  everyone.
- The agent works in other repositories too. To give another repository its own rules, follow the
  steps in the comment at the top of `.telemetry-rules.md`.
- These files are local to your machine. You will not get later changes unless someone sends you
  the updated files.
- If a finding is wrong, send it back to whoever shared this with you. The rules are tuned from
  exactly that feedback.

## The optional prefilter

`telemetry-prefilter.py` needs Python 3.8 or newer and no packages. It does not use Copilot. It
tells you in a second or two whether a diff touches any logging, exception, async or I/O code:

```
python telemetry-prefilter.py              # this branch against the default branch
python telemetry-prefilter.py --staged
python telemetry-prefilter.py --worktree   # uncommitted changes
python telemetry-prefilter.py --help
```

The agent does not use this script.
