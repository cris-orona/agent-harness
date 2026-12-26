# agent-harness

[![tests](https://github.com/cris-orona/agent-harness/actions/workflows/tests.yml/badge.svg)](https://github.com/cris-orona/agent-harness/actions/workflows/tests.yml)

Small tools that let one person direct many coding-agent sessions (Claude Code) with human gates.

I run dozens of sessions a day: terminal tabs on a laptop (Herdr, a terminal multiplexer for agents) and tmux
sessions on a server. Left alone, they step on each other, wait on things nobody tracks, and touch production
without a clear yes. These scripts add ownership, waiting, and approval around the sessions. I call the result a
software factory: many workers, one human who decides.

Status: extracted from a personal setup. It works for me. Expect to adapt it: paths, hosts, and some message texts
are mine. Some card texts are still partly in Spanish (see "Known rough edges").

The story behind it: [How I run a software factory of coding agents](https://crisorona.me/blog/software-factory.html).

Related: [polar](https://github.com/cris-orona/polar), the approval inbox these tools talk to.

## Quickstart

You need Python 3.9 or newer and `git`, on macOS or Linux. There is nothing to install from a package index.

```
git clone https://github.com/cris-orona/agent-harness.git
cd agent-harness
python3 -m venv .venv && .venv/bin/python -m unittest discover -s tests   # takes a few minutes
AGENT_BUS_DB=/tmp/agent-bus-demo.db python3 bin/agent-bus sessions      # lists sessions; a new bus prints only the column names
```

## The loop

```
  coding sessions (laptop tabs, server tmux)
        |  hooks register each session, its PRs, its chat threads
        v
  agent-bus  -- claim / park (typed waits) / handoff / initiatives -->  SQLite bus.db
        |                                            ^
        | needs a human                              | wait met -> resume the session
        v                                            |
  approval app (Polar)  -- owner taps Go / edit / no --> polar-notify  (types the answer into the session)
        |
        v
  release desk (one session)  -- one Go per batch -->  staging -> main
        |
        v
  prod-op  -- pin, ask, run exactly once after Go -->  production step
```

Polar is the separate Slack approval app these tools talk to (`polar ask ...`, `polar status`, `polar list`).
Any approval app with the same few commands can replace it.

## Tools

All are single-file Python 3 scripts with no third-party packages. Python 3.9 or newer.

### agent-bus
A SQLite bus of who owns what. Sessions claim a topic, a PR or a chat thread. A session can park with typed
waits and resume when the first one is met. A long session can hand off to a fresh one with a note.

```
agent-bus claim topic "billing export"        # own work that has no PR or thread yet
agent-bus claim pr my-repo#42
agent-bus owners pr my-repo#42                # JSON list, primary first
agent-bus park --wait person:Alex --wait time:+3h --wait ci:my-repo#42 \
               --about "reply on tariff" --note-file note.md
agent-bus handoff --note-file - --about "continue the import"
agent-bus initiatives                         # the owner's top-level goals
agent-bus pin "watch this"                   # mark this session as hand-watched; `unpin`, `pins` undo and list
agent-bus redeliver 123                       # send a row again that ended in the router inbox
agent-bus limit-log --since 24h [--all]     # what the limit sweeps did and why they did not act (--all adds wait lines)
agent-bus hook < hook.json                    # Claude Code hook entry point
```
A message with no place for its session ends as a done row with a line in the router inbox. `redeliver <id>` sends
its full text again to the session or its handoff successor. It refuses a row that must not go twice (the text may
already be typed, the wait was cancelled, past its 3 days, an agent machine, an unknown session, or a `--if-live`
row). A handoff successor that starts now has no pane yet: a message for it stays queued for up to 10 minutes
(`SUCCESSOR_START_S`) and does not go to the inbox.
`agent-bus move-all` (client role) moves the live laptop sessions to the server. A session moves only when the repos
it used are on GitHub with an allowed owner, or on the server. `agent-bus move-overload` (macOS) moves one idle
session when the laptop is short of memory. It is off until `--on`; run it from cron or launchd every 5 minutes.

A pinned session (`pin [label] [--initiative <slug>]`, table `session_pins`) is marked as hand-watched, so a tool that
tidies idle sessions can skip it. `pin` renames the Herdr tab to «📌 label» (best effort); `unpin` gives the tab its
number back when the label still starts with the pin emoji; `pins [--ids]` lists the live pins.
Wait kinds: `person`, `thread`, `time`, `prod`, `ci`, `polar`. Read `agent-bus --help` for everything.
Roles: `local` (default, one machine), or `server` + `client` (the bus lives on a server and the laptop reaches it
over ssh). Set `AGENT_BUS_ROLE` or `~/.config/agent-bus/role`.

Every `claude` the bus starts or resumes (starter, handoff, wake; laptop and server) passes `--permission-mode auto`
right after the session id (`PERMISSION_FLAG`): nobody watches these sessions, so they do not depend on Claude Code's
default mode. A resumed session takes this mode too, also when its mode was changed by hand before.

Reasoning effort: a new session gets the level asked for (`start-flag --effort`), else the default of its tier
(build = high, routine = medium), else no `--effort`. The bus records it (event `effort`), and the Stop hook, `park` and
`handoff` record the level and the model of the last non-subagent assistant line, so `/effort` counts (a turn that a
person started with `ultrathink` does not). A resume, handoff, fresh wake, move and lane start (from the last holder)
pass the recorded level: an asked one or a tier default on every model, an observed one only on the model it was seen
on, because the settings have a level for each model. An error there never stops a start. `start-flag` and `resume-flag`
print it only with `--with-effort` (`--model M --effort E`), so that a launcher that expects only the model keeps
working.

Room on the laptop (client role): each laptop heartbeat also writes `room` in its `machines` row: free memory, memory
pressure, swap, load, CPUs, lid, battery and the tasks a laptop task runner holds (its state file `SERVER_TASKS_STATE`,
limit `LAPTOP_TASK_MAX`), null for a value it could not read (the measure uses macOS tools). `agent-bus laptop-room
[--json]` answers if a new task may go to the laptop by itself: `{"available", "code", "why", "room", "at"}`. It says
no when the last beat is old, the laptop came back less than 15 minutes ago (2 minutes with no beat count as an
absence), the lid is closed, a value is missing, or memory, load, tasks
or battery is past its limit (the `LAPTOP_ROOM_*` constants of `agent-bus`, each with its reason; env
`AGENT_BUS_LAPTOP_ROOM_<name>` changes one). `--here` measures now, on the laptop itself. It changes nothing. The task
runner is not included here, so with no state file the answer is «no data».

### prod-op
A production step is pinned (a copy of its script folder plus file hashes), sent as an approval card, and run
exactly once after the owner chooses Go. The card title carries the hash. Changing the pinned files after the card
voids it. Only one kind ships: `script`. Add your own (a flag write, a dashboard publish) as a plugin.

Plugins: set `PROD_OP_PLUGINS=<dir>`. prod-op imports each `<dir>/*.py` (name order) and calls `register(op)`;
`op` is the prod-op module. A plugin adds one kind:

```python
def build(args, op_dir):          # -> (spec, summary, dry_text, detail); raise op.Refuse("text") to refuse
    return {"kind": "toy", "word": args.word}, "toy " + args.word, "dry: ...\n", "Toy says " + args.word

def apply(spec, op_dir, polar_id):  # runs only after Go -> (exit_code, output_text)
    return 0, "done\n"

def register(op):
    op.register_kind("toy", build, apply, lambda parser: parser.add_argument("--word", required=True))
```

`--why`, `--requester` and `--requester-label` exist for every kind. `op` also gives `Refuse`, `run_cmd`, `canon`,
`tail` and `NAME_RE`. A kind name that exists already is an error. Keep a plugin's settings (project refs, token
paths) in your own config file, not in this repo.

```
prod-op request script --name backfill-orders --why "fill 120 missing rows" --explain-file why.md   # needs $PROD_OP_SCRIPT_ROOT/backfill-orders/run.sh dry|apply
prod-op run <id>          # only after Go; refuses a second run
prod-op show <id> | list [--lane A|S|B|C]
prod-op undo <id>         # lane A or S, after the owner picks Undo on the notice card
```

Lane S (standing go). The owner allows reviewed scripts in advance, so a script runs at once and the owner gets
a notice card (Undo only when `run.sh` has a real `undo` case; a comment that names undo does not count). It is off
until `PROD_OP_S_ORG` names a GitHub organisation. A script runs in lane S only when prod-op itself sees all of
these: `--pr <repo>#<n> --path <folder>` names a PR merged into `staging` or `main` of a repo of that organisation,
and every script file (all but `explain.md`) is a changed file of that PR and byte-identical (git blob hash) at its
merge commit; no feature flag named (such a script is never lane B either), no destructive statement (DELETE, TRUNCATE, DROP, ALTER ... DROP, UPDATE with no WHERE, recursive
rm, API or CLI delete), no money word, no message word and no hidden code (a file outside the folder or one that is not in the snapshot, a path under another variable or a home folder, a `cd` to another folder, any call of `npm`, `pnpm`, `yarn` or `bun`, `curl | sh`,
`eval`, `npx`) in the script files; and `bash run.sh dry`, run by prod-op on a copy of the pinned folder, exits 0
within 300 s. A failed check gives the card lane of today, and `prod-op show` / `list` print the first reason. At
most 10 S runs a day; after 2 failed S runs in a UTC day lane S is closed until the next day. Kill switch:
`PROD_OP_STANDING=off` or `PROD_OP_LANES=off`, in the environment or in the tmux global environment
(`tmux set-environment -g PROD_OP_STANDING off`). A file in the state folder cannot change it. `prod-op run` refuses
lane S ops.

### polar-notify
No model, runs every few seconds from cron/launchd/systemd. It reads decided approval cards and types the owner's
choice into the session that asked (through `agent-bus deliver`). A parked session is resumed instead.

### herdr-deliver
Types a message into a Claude Code pane or tmux session and makes sure it is submitted, without clobbering text
the owner is typing. `agent-bus` uses it.

### harness-alarm
Makes one delivery failure loud through a channel that does not use Polar, so a broken approval app cannot hide
its own failure. On the server it tries a push command, then a Slack DM from a bot token file. On a laptop it runs
the same command on the server over ssh, then a local notification. A key that was sent is quiet for
`--repeat-min` minutes (default 60); a failed send is tried again on the next call. Every call writes one line to a
log. `agent-bus` and `polar-notify` call it after repeated failures (for example `polar list` fails 3 runs in a
row). They also call it when something that the owner must act on stops: a stuck session, a dialog, a stopped
session starter. `harness-alarm` is the only limiter: a caller calls it at every look while the stop lasts.
`--clear` sends one recovery notice, only for a key that rang; `--end` ends a key with no notice. A push command
that exits 3 held the alarm back, and the next call tries again. `HARNESS_ALARM=0` turns it off.

```
harness-alarm --key polar-down --title "Polar is down" --text "polar list failed 3 times" --repeat-min 60
```

A session that waits at a dialog (a permission, a question) rings the owner's phone after 5 minutes (`DIALOG_MIN`
in `agent-bus`), with the session, the tool and the description that Claude wrote (never the command: it can hold a
secret). A forgotten draft rings after 10 (`STUCK_MIN`). The server reads its tmux screens. The laptop reads its
Herdr panes and writes the events `dialog-open` and `dialog-over`; the server rings from them, so a laptop that
sleeps after that still rings; while it is away the ring does not repeat. When a subagent asks, the notice says so:
the rest of the session goes on. No agent answers the dialog.

### harness-canary
An hourly end-to-end test of the whole chain (run it on the server from cron or launchd). It plays a session in
tmux, asks a 2-option card with `polar ask decision --canary`, answers it through the approval app's web API, and
checks that polar-notify types the answer into the session. A failed step calls `harness-alarm` with the key
`canary:<step>`. Optional steps (the web app can read the card, push works) are skipped when their command is not
set. The result of the last run is in `<state>/last.json`. `harness-canary --reader` is the fake session it starts.

`MANDO` in some variable names is the name of my own web app for the approval cards.

| Variable | Meaning | Default |
|---|---|---|
| `HARNESS_ALARM` | `0` turns harness-alarm off | on |
| `HARNESS_ALARM_BIN` | path of harness-alarm (agent-bus, polar-notify, canary) | `harness-alarm` on PATH, else `~/.local/bin/harness-alarm` |
| `HARNESS_ALARM_STATE_DIR` | quiet-time state and log | `~/.local/state/harness-alarm` |
| `HARNESS_ALARM_PUSH_CMD` | push command prefix (gets `send --title T --body B --url / --tag K`) | none: no push channel |
| `HARNESS_ALARM_PUSH_CWD` | folder where the push command runs | current folder |
| `HARNESS_ALARM_SSH_CMD` | ssh prefix the laptop uses to reach the server | `ssh -o BatchMode=yes ... $AGENT_BUS_SERVER_HOST` |
| `HARNESS_ALARM_SLACK_TOKEN_FILE` | Slack bot token file (mode 0600) | `~/.config/harness-alarm/slack-token` |
| `HARNESS_ALARM_SLACK_CHANNEL` | Slack DM channel id, or the file `~/.config/harness-alarm/slack-channel` | none: no Slack channel |
| `HARNESS_CANARY_DIR` | canary state folder | `~/.local/state/harness-canary` |
| `HARNESS_CANARY_TMUX` | tmux binary | `tmux` |
| `HARNESS_CANARY_HOST` | host name the bus knows the canary session by | `AGENT_BUS_SERVER_HOST`, else `server` |
| `HARNESS_CANARY_POLAR_API`, `HARNESS_CANARY_TOKEN` | web API URL and token file used to answer the card | none: answer and delivery steps skipped |
| `HARNESS_CANARY_MANDO_STORE_CMD` | command run as `<cmd> canary-visible <card id>` | none: step skipped |
| `HARNESS_CANARY_MANDO_PUSH_CMD` | command run as `<cmd> health` | none: step skipped |
| `HARNESS_CANARY_PUSH_HINT` | text of the push-off alarm (one alarm per 12 h) | a generic «turn push on again» line |
| `HARNESS_CANARY_DRIFT_REPOS` | colon-separated git repos that must match `origin/main` (dirty tree or unmerged HEAD alarms once per 12 h) | none: drift step skipped |
| `HARNESS_CANARY_FETCH_TIMEOUT` | seconds for the drift step's `git fetch` (a failed fetch is not drift) | `20` |
| `AGENT_HARNESS_REPO` | harness git repo that `agent-bus machines` reads the commit from | `~/agent-harness` |
| `AGENT_BUS_TZ` | time zone of `agent-bus followup` times (an IANA name) | `UTC` |
| `AGENT_BUS_TRUST_ROOTS` | comma list of folders in `~` where `agent-bus trust` may pre-accept Claude folder trust | `work` |
| `HARNESS_CANARY_MANDO_CWD` | folder where those two commands run | current folder |
| `HARNESS_CANARY_WAIT`, `HARNESS_CANARY_SHOWN_WAIT` | seconds to wait for delivery (90) and for the card to be shown (45) | 90, 45 |

### Release desk (docs/release-desk.md)
Not code: a contract for one long-lived agent session. It owns every `staging` to `main` promotion. Feature
sessions only merge into `staging` and leave `release-desk:` comments on their PR.

### examples/CLAUDE.md
The operating rules my agents follow: when to ask, how to claim and park, which model reads, how to report, how
chat goes in through a router and out through the approval app.

## Configuration

Every tool reads its settings from the environment. To set them once for every caller (a shell, a launchd job, a
Claude Code hook, cron), put plain `KEY=VALUE` lines in `~/.config/agent-harness/env`. A tool fills each value that
is not already set in its environment; `~/` at the start of a value, or after a space, becomes your home folder.
`AGENT_HARNESS_ENV_FILE` picks another file, and `AGENT_HARNESS_ENV_FILE=""` turns the file off.

```sh
# ~/.config/agent-harness/env
AGENT_BUS_SERVER_HOST=my-server
AGENT_BUS_OWNER_NAMES='ada,u012345'
POLAR_BIN=~/polar/bin/polar
```

| Variable | Meaning | Default |
|---|---|---|
| `AGENT_BUS_ROLE` | `local`, `server` or `client` | `local` |
| `AGENT_BUS_DB` | path of bus.db | `~/.local/state/agent-bus/bus.db` |
| `AGENT_BUS_SERVER_HOST` | ssh host of the server (client role) | `server` |
| `AGENT_BUS_SERVER_TMUX` | tmux binary on the server | `tmux` |
| `AGENT_BUS_GH_ORG` | GitHub org or user whose PRs the hook tracks | `your-org` |
| `AGENT_BUS_GH_EXTRA_REPOS` | comma separated `owner/repo` names outside that org whose PRs the hook also tracks | empty |
| `AGENT_BUS_OWNER_NAMES` | comma list of the owner's chat names or ids (not treated as "another person") | `owner` |
| `AGENT_BUS_SAID_APPS` | comma list of chat apps that put a `[Desde <name>]` mark before the owner's text (`agent-bus said` drops the mark and the app's own lines) | empty |
| `AGENT_BUS_OVERLAP` | `0` turns off the same-file record and notice between sessions | on |
| `AGENT_TASK_MODEL` | model for sessions the bus starts | `opus` |
| `POLAR_BIN` | approval app CLI (agent-bus, polar-notify and prod-op) | `polar` |
| `PROD_OP_SCRIPT_ROOT` | folder of prod-op script folders | `~/.local/share/agent-tasks` |
| `PROD_OP_PLUGINS` | folder of prod-op plugins (`*.py`, see prod-op) | none |
| `PROD_OP_S_ORG` | GitHub organisation whose merged PRs prod-op lane S trusts; unset turns lane S off | none |
| `PROD_OP_STANDING` | `off` turns prod-op lane S off (also read from the tmux global environment) | on |
| `PROD_OP_S_DAILY_MAX` | lowers the lane S daily cap (it cannot go above 10) | `10` |
| `PROD_OP_DRY_TIMEOUT` | seconds that prod-op waits for the lane S dry run (1 to 1800) | `300` |
| `PROD_OP_FLAG_EXTRA` | one more regex of names that change a feature flag; a script with one needs its card | none |
| `PROD_OP_REHEARSAL_HOURS` | hours between two rehearsal cards of the release desk; `0` turns the wait off | `2` |
| `PROD_OP_SECRET_EXTRA` | one more regex that prod-op hides in output | none |
| `PROD_OP_TMUX` | tmux path for prod-op when it is not on PATH | `tmux` |
| `AGENT_BUS_LANG` | `en` or `es`: the fixed owner-facing texts (attach line, two-copies and taken-over notices, prod-op card) | `en` |
| `AGENT_BUS_MODEL_FULL_CMD` | command that exits 0 when the premium model is at its limit (then new sessions start on `opus`) | unset (never full) |
| `AGENT_BUS_MOVE_NOTE_TOOLS` | sentence about the CLI tools that need no browser, in the note of a session moved to the server | `CLI tools need no browser here.` |
| `AGENT_BUS_MOVE_OWNERS` | comma list of more GitHub owners (`owner` or `owner=ssh-alias`) whose repos may move to the server, besides `AGENT_BUS_GH_ORG` | none |
| `AGENT_BUS_LOOSE_ROOT` | folder in `~` that is mostly loose folders; a session that used a file of it that is in no Git repo stays on the laptop. A folder there that holds repos, and a loose file that only a subagent used, keep it there only when a loose file is new or changed since the session started | `personal` |
| `AGENT_BUS_MOVE_OVERLOAD` | `1` or `0`: turns `move-overload` on or off, over the `--on` / `--off` switch | off |
| `AGENT_BUS_POLAR_PLIST` | launchd plist on the server from which `move-overload` reads `POLAR_TASK_MAX` and `POLAR_TASK_MIN_FREE_GB` | none: 4 sessions, 2.5 GB |
| `POLAR_NOTIFY_SKIP_EXTRA` | comma list of extra requester prefixes polar-notify skips | none |

## Not included, and why

- The approval app (Polar) itself: separate project.
- The Slack router, the task coordinator, the release-desk gate script and the dashboards: tied to my chat
  workspace and my machines.
- Company skills, ticketing and database integrations, secret wrappers, account switching: specific to my employer
  and they touch credentials.
- Feature-flag, Grafana and SQL kinds of prod-op: they are plugins in my private setup. Only `script` is generic.

## Requirements

Python 3.9+, `git`, `gh` (for CI waits). Optional: tmux (server sessions), Herdr (laptop tabs), ssh (client role),
an approval app with a `polar`-like CLI.

## Tests

```
python3 -m venv .venv && .venv/bin/python -m unittest discover -s tests
```
CI runs them on every push and pull request to `main`: [tests workflow](https://github.com/cris-orona/agent-harness/actions/workflows/tests.yml).
They use a temp database and fakes. They never reach a server. `tests/_isolate.py`
puts a fake `polar` first on PATH and blocks the real one, so a test that calls Polar without its own stub fails
instead of sending a real card. Alarm settings point at nothing, so no test sends a push or a Slack message.

## Known rough edges

- Some owner-facing card texts and the Polar status words in `polar-notify` are in Spanish. Translate them.
- The hooks installer is not included. Register `agent-bus hook` for Claude Code hook events yourself.
  For the same-file notice, also register it for `PostToolUse` with the matcher `Edit|Write|NotebookEdit|MultiEdit`
  and `"async": true`, so an edit waits for nothing.
- It assumes macOS or Linux, and a single owner.

## License

MIT, Copyright (c) 2026 Cris Orona.
