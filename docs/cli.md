# CLI reference

`jmri-cli` talks to JMRI directly — no MCP/JSON-RPC involved. It's a
convenience tool for exercising the same JMRI logic the MCP tools use, without
needing an MCP client (Claude, Kira, ...) in the loop. Useful for quick manual
checks against a real layout, or for debugging. `power`/`roster`/`status`/
`light`/`turnout`/`sensor`/`block`/`signal`/`cache`/`throttle find`/`findr`/
`findg`/`sniff` use `jmri_client/` (one-shot HTTP) or touch no JMRI connection
at all, and work the same whether typed one-shot from a plain terminal or at
the shell prompt.

Every other `throttle` subcommand (`acquire`/`release`/`speed`/`stop`/
`estop`/`forward`/`reverse`/`on`/`off`/`engine-start`/`engine-stop`), plus
`session-start`/`session-end`, **requires the interactive shell** — see
"Interactive shell" below for why. Running one of these as a plain one-shot
command is refused outright, before any JMRI contact:

```bash
$ jmri-cli throttle on 4
Error: `throttle on 4` needs a persistent connection to leave the locomotive in the state it just set — run `jmri-cli` with no arguments to open the interactive shell, then run `throttle on 4` there.
```

This isn't just "won't persist" — JMRI releases a throttle the instant its
WebSocket connection closes, and releasing while a function like lights is
still active leaves the decoder in an unpredictable state, observed live as
a flipped direction on the physical locomotive (issue #59). A one-shot
connection always closes right after the command returns, so these commands
used to silently undo themselves; they're refused now instead of running
and then breaking their own result.

See [install.md](install.md) if `jmri-cli` isn't found on your PATH.

Every command needs to know where JMRI is — set `JMRI_URL`, or rely on the
default `http://localhost:12080`:

```bash
export JMRI_URL=http://localhost:12080
```

Run `jmri-cli` with **no arguments at all** to launch the interactive shell
(see below) — a single long-lived connection for indefinite locomotive
control, and the only way to run any throttle/session command above.
`jmri-cli -h`/`--help` instead prints the welcome banner and full
command list and exits immediately, same as always; it does **not** launch
the shell. Every leaf subcommand's own `-h` shows a copy-pasteable example in
its epilog — there's no separate `examples` command, the examples live where
you're already looking.

## Shell tab-completion (inside the interactive shell)

Inside the interactive shell (bare `jmri-cli`, see below), pressing Tab
completes not just command/flag names but also real system, locomotive,
light, turnout, sensor, signal, and block names pulled from JMRI — e.g.
`power on z<TAB>` at the `jmri-cli>` prompt completes to `power on 'DCC++
Zou'` if that's a matching system name JMRI currently knows about. For
lights/turnouts/sensors/signals/blocks, Tab offers the human-friendly label
you set in JMRI (e.g. "Parc", "Depot Lighting") rather than JMRI's internal
system name ("IL1") whenever one is set — the same name `light`/`turnout`/
`sensor`/etc. commands already accept and resolve by fragment. Matching
is case-insensitive (`z<TAB>` matches `DCC++ Zou` even though the real name
is capitalized), and a name containing spaces is completed already
shell-quoted so it stays one argument. No setup needed — this works out of
the box in the shell prompt.

Suggestions are backed by a short-lived local cache (see
`~/.jmri-cli/completion_cache/` in the `cache` section below) rather than a
live JMRI call on every keystroke — a name added to JMRI seconds ago may
not appear until the cache expires (60s) or `jmri-cli cache clean
--completions` is run; this never affects the actual command, only what
Tab suggests. This is specific to the interactive shell's own `readline`-based
completion — one-shot commands typed directly at your OS shell (bash/zsh)
are not completed by `jmri-cli` itself.

`signal set <name> <TAB>` is a special case: unlike every other completion
kind above (a flat, context-free list), the aspect positional's candidates
depend on which mast was already typed earlier on the same line — Tab looks
up that specific mast's own valid aspects (same data as `signal aspects
<name>`, cached per mast name) rather than one shared list for every mast.

`throttle on <loco> <TAB>` / `throttle off <loco> <TAB>` work the same way:
once a locomotive is typed, Tab offers both the plain `F0`-`F28` range and
that locomotive's own roster-labeled function names (same data as `roster
functions <name>`/`throttle function <name>`), cached per locomotive rather
than one shared list. A locomotive with no labeled functions, or one Tab
can't resolve yet, still gets the bare `F0`-`F28` range — `throttle on`/`off`
always accept a plain number regardless of labels.

## Design pattern: bare group = smart default, verb elevation

Two rules apply consistently across every command group below:

- **A group whose members share an obvious "just show me the state" default
  doesn't force typing a leaf name.** Bare `jmri-cli power` behaves exactly
  like `power status`; bare `roster` like `roster list`; bare `throttle`
  like `throttle list`; bare `light`/`turnout`/`sensor`/`block`/`signal` like their
  own `list`.
- **A state value that would otherwise be a positional argument (on/off,
  forward/reverse, close/throw) is elevated to be the subcommand name
  itself**, and the target becomes an *optional* fuzzy argument that
  defaults to "every member of the group" when omitted — `power on`/`power
  off`, `throttle forward`/`throttle reverse`, `light on`/`light off`,
  `turnout close`/`turnout throw`. `jmri-cli power on` turns every system
  on; `jmri-cli power on zou` turns on just the one matching `"zou"`.

## Interactive shell (`jmri-cli` with no arguments)

```bash
$ jmri-cli
jmri-cli interactive shell. Type `exit`, `quit`, or Ctrl-D to leave.
jmri-cli> throttle acquire 3
address=3 speed=0.0 forward=True (acquired)
jmri-cli> throttle speed 3 40
address=3 speed=40%
jmri-cli> throttle stop 3
address=3 stopped
jmri-cli> exit
```

The shell opens **one WebSocket connection for the whole session** and reuses
it for every command you type — this is what makes throttle/session commands
possible at all: a throttle only means anything on the connection that
acquired it, and JMRI releases it the instant that connection closes. Inside
the shell, a nonzero speed or an active function (lights) genuinely persists
between commands, because the connection stays open until you exit — this is
the only way `jmri-cli` can leave a locomotive moving, lit, or acquired for
you to keep working with.

**Multiple commands on one line**: separate them with `;`, e.g.
`throttle on 4; throttle speed 4 40` runs both in order, same as typing them
on separate lines. `;` is purely a line-separator — nothing more: each
segment is queued and dispatched one at a time through the exact same code
path a normally-typed line uses, with the exact same timing. An exit word
(`exit`/`quit`/`bye`) as one of the `;`-separated commands stops processing
the rest of the line and exits the shell immediately, same as typing it
alone.

Because `;` adds no waiting of its own, a `--hold` and a following command
chained on the same line run back-to-back with no delay — `speed 4 20
--hold 5; release 4` does NOT wait for the 5-second hold, since `--hold`
schedules the ramp/hold/auto-stop as a background task and returns
immediately (see "`--hold`" below). Use `wait` to block until a pending
hold actually finishes before chaining a command that should run after it:

```
jmri-cli> speed 4 20 --hold 5; wait 4; release 4
```

`wait [loco]` blocks until the named locomotive's pending `--hold` (or,
with no `loco`, every locomotive's pending hold) finishes; it's a no-op if
nothing is pending. Same shell-only restriction as the other stateful
commands below.

`--hold` is **optional** on `speed`/`forward`/`reverse` inside the shell —
omitting it means "hold this speed/direction until I type another command,"
since the shell itself is the indefinite hold (see "Mandatory `--hold`"
below for why a plain one-shot invocation can't do this, which is exactly
why these commands require the shell in the first place).

**Sentence syntax**: inside the shell only, two friendlier alternatives to
`speed <loco> <pct> [--rampup U] [--hold H] [--rampdown D]` are also
accepted — a pure front-end translation onto the exact same command, not a
different algorithm:

```
jmri-cli> speed Autorail at 30 for 30 up 5 down 6 forward
jmri-cli> move Autorail forward at 30 for 30
```

`for`/`up`/`down` are just `--hold`/`--rampup`/`--rampdown` under a friendlier
name, `at` is optional filler before the percentage, and a duration accepts
a `10s`/`5m`/`1h` unit suffix (a bare number still means seconds, matching
`--hold`'s own existing meaning). `speed` puts the loco first and the
direction word (`forward`/`reverse`) last; `move` puts the loco first too,
but the direction word (if any) comes right after it, before `at`/the
percentage. Both forms accept the loco as a name, name fragment, or raw
DCC address, same as every other `throttle` command.

If you state `forward`/`reverse`, that's dispatched as a **separate,
sequential command** — exactly as if you'd typed `throttle forward
<loco>` (or `reverse`) on its own line right before the `speed` line, not a
computed sign flip. This only engages when at least one of these keywords
is actually present; a plain `speed 3 40` is completely unaffected and
still goes through the ordinary `speed` shortcut below. A `move` line that
doesn't parse (unrecognized trailing word, malformed duration) prints a
parse error, since `move` isn't a real one-shot command with its own `-h`
to fall back on. `speed -h`/`throttle speed -h` mentions this shell-only
form in its own help text too.

Both sentence forms honor an active `select`ion the same way every other
`throttle` command does (see "Selecting a locomotive" below): with a loco
selected, its own loco word can be omitted entirely — `move at 30 for 30`
targets the selected loco, and a loco stated explicitly on the line still
overrides the selection for that one command. Both forms also TAB-complete
their own keywords (`at`/`for`/`up`/`down`/`forward`/`reverse`) at every
point in the sentence where one is still legal to type, the same way
subcommand flags complete elsewhere — durations and the percentage itself
are free-form numbers and aren't completable.

**Selecting a locomotive**: `select <loco>` (name, name fragment, or DCC
address) picks a locomotive for the rest of the session, so you don't have
to repeat it on every command; `clear` deselects. TAB-completes roster names
on its own argument, same as `speed`/other commands taking a loco. The
prompt shows the selected loco's name:

```
jmri-cli> select Autorail
Selected Autorail (address=4) — omit the loco on throttle/roster commands to target it, `clear` to deselect.
Autorail> stop
address=4 stopped
Autorail> speed 40
address=4 speed=40%
Autorail> function-on F0
address=4 F0=on
Autorail> clear
Cleared selection (Autorail).
jmri-cli>
```

Once selected, any command whose loco/name would otherwise be **optional**
(`stop`, `estop`, `forward`, `reverse`, `function-on`/`function-off`,
`wait`, `engine-start`/`engine-stop`, ...) targets **only** the selected
locomotive when you omit it — this **replaces** that command's normal
"every locomotive touched so far this session" bulk fallback for as long
as a selection is active, it doesn't add to it. Commands whose loco/name is
normally **mandatory** (`throttle speed`, `roster functions`) also become
effectively optional: `speed 40` with Autorail selected means
`speed Autorail 40`. This includes both sentence forms above — `move at 30
for 30` with Autorail selected means `move Autorail at 30 for 30`. A loco
named explicitly on the line always overrides the selection for that one
command — `speed Boite 40` acts on Boite à Sel regardless of what's
currently selected, and the selection itself is unchanged afterward.

TAB-completion knows about the selection too: with a loco selected,
`function-on <TAB>` skips straight to that loco's own function numbers and
labels instead of still offering roster names for the loco slot you no
longer have to type — same context-dependent function completion
`throttle on <loco> <TAB>` already gives once a loco is typed explicitly.
Typing a loco explicitly on the line (overriding the selection for that
command, as above) is still recognized correctly and completes its own
function slot, not the selected loco's.

`select` doesn't contact JMRI or acquire a throttle by itself — it only
resolves the name against the roster and remembers it; the throttle is
still acquired lazily on the first real command, same as every other
`throttle` command. Exiting the shell (or `clear`) drops the selection;
it isn't persisted across shell restarts.

`throttle sniff` is rejected inside the shell with a message pointing you at
running it in a second terminal instead — it needs its own connection and
its own indefinite Ctrl-C loop, which would otherwise block the shell's own
prompt.

Type `help`, `-h`, or `--help` at the prompt for the same banner and command
list `jmri-cli -h` shows outside the shell. `help` also works mid-line as a
stand-in for `-h`, e.g. `throttle help` or `throttle speed help` show that
subcommand's own help text, same as `throttle -h`/`throttle speed -h`.

**Exiting always releases what the shell holds**: typing `exit`/`quit`/`bye`,
pressing Ctrl-D, or pressing Ctrl-C at the prompt all release every
locomotive this shell's connection still holds before closing it — every
active function is turned off first, with the same safety sequence
(turn off, settle, then release) `throttle release` itself uses, so exiting
never leaves a locomotive with lights on and no connection to safely turn
them off (issue #59). If anything is also still moving, you're asked first:

```
1 loco(s) in motion (address(es) 3). Stop them all before exiting? [Y/n]
```

Enter or `y` ramps every moving locomotive down to 0 over a fixed 3-second
window, then releases everything and exits cleanly. `n` skips the ramp-down
(the release-with-lights-off step still happens either way) and prints a
stderr warning that
the locomotive(s) are being left in their current state — JMRI will keep
them moving until something else (another client, physical intervention)
stops them, since releasing the throttle does not stop the loco. If nothing
is moving, you're not prompted at all.

**Command history**: the shell persists every line you type to
`~/.jmri-cli/shell_history`, and reloads it the next time you launch the
shell — up/down arrow at the prompt recalls previous commands, including
ones from earlier sessions, exactly like a regular Unix shell. This is
provided by the stdlib `readline` module; on a platform where `readline`
isn't available (some Windows Python builds), the shell still works, it
just doesn't remember history between sessions or support arrow-key
recall. Capped at 1000 lines (oldest entries drop off first). See
"`jmri-cli cache`" below for how to clear this file.

**TAB completion**: pressing TAB at the prompt completes the command word
or subcommand you're currently typing. A completion that resolves to
exactly one candidate gets a trailing space added automatically, so you
can keep typing the next argument right away with no manual space:

```
jmri-cli> thr<TAB>
jmri-cli> throttle 
jmri-cli> throttle sp<TAB>
jmri-cli> throttle speed 
jmri-cli> throttle speed 3
```

With nothing typed yet, TAB lists every top-level group and shortcut
(`cache`, `power`, `throttle`, ..., `speed`, `stop`, `forward`, ...) plus
`exit`/`quit`/`help`. When more than one candidate matches (an ambiguous
prefix), TAB fills in only the common part and rings the terminal bell —
same as a normal shell — with no trailing space added, since the word
isn't finished yet. Once the word you're typing starts with `-`, TAB
completes that command's own `--flags` instead of subcommand names —
including with nothing typed yet right after a leaf's positionals, e.g.
after `throttle speed 3 40`, a bare TAB offers `--rampup`/`--rampdown`/
`--hold`/`--help`:

```
jmri-cli> throttle speed 3 40 --ram<TAB>
jmri-cli> throttle speed 3 40 --ramp
jmri-cli> throttle speed 3 40 --rampu<TAB>
jmri-cli> throttle speed 3 40 --rampup 
```

Positional values already typed on the line (a loco address, a
percentage) don't affect this — TAB still knows you're completing
`throttle speed`'s own flags, not starting a new subcommand. Completion
candidates (both subcommand names and flags) are derived directly from the
same argparse command tree the shell parses your line with, so they can
never fall out of sync with the real command set — a new subcommand or
flag is completable automatically, with no separate list to maintain.
Like history, this relies on the stdlib `readline` module and is silently
unavailable on platforms without it (the shell still works, just without
TAB completion).

## `jmri-cli cache` / `cache info` / `cache clean`

`jmri-cli` keeps three independent local targets under `~/.jmri-cli/`, none
of which is a source of truth for anything JMRI-side — all are safe to
delete at any time; they just regenerate empty and refill from normal use:

| File/dir | Written by | Contents |
| --- | --- | --- |
| `~/.jmri-cli/throttle_state.json` | every `throttle speed`/`stop`/`forward`/`reverse`/`on`/`off`/etc | Last-known speed/direction/functions per DCC address this CLI has touched. Read by `throttle list` and the "Why `throttle` has a local cache" cache described above. |
| `~/.jmri-cli/shell_history` | the interactive shell (see above) | Persisted readline command history, up to 1000 lines. |
| `~/.jmri-cli/completion_cache/` | shell tab-completion (see "Shell tab-completion" above) | One short-TTL JSON file per entity kind (systems, roster, lights, turnouts, sensors, signals, blocks) with the name list last offered by Tab completion. |

Neither `cache info` nor `cache clean` ever contacts JMRI — no WebSocket or
HTTP call is made by either, so both work identically one-shot or typed at
the shell prompt.

**`cache info`** (also the bare-`jmri-cli cache` default) prints the full
path of all three and whether each currently exists on disk:

```bash
$ jmri-cli cache info
throttle state: /home/user/.jmri-cli/throttle_state.json (exists)
shell history: /home/user/.jmri-cli/shell_history (not present)
tab-completion cache: /home/user/.jmri-cli/completion_cache (exists)
```

**`cache clean`** deletes them. With no flags, all three are removed — the
common case, a full reset. `--state` clears only `throttle_state.json`;
`--history` clears only `shell_history`; `--completions` clears only
`completion_cache/`; combining flags scopes the clean to just those given,
leaving the rest untouched. The printed message explicitly lists the full
path of every file actually deleted, so it's never ambiguous what changed
on disk. A file that doesn't already exist is silently skipped (not an error):

```bash
$ jmri-cli cache clean
Cleared:
  /home/user/.jmri-cli/throttle_state.json
  /home/user/.jmri-cli/shell_history
  /home/user/.jmri-cli/completion_cache/system.json

$ jmri-cli cache clean
Nothing to clean — cache files don't exist.

$ jmri-cli cache clean --state
Cleared:
  /home/user/.jmri-cli/throttle_state.json

$ jmri-cli cache clean --completions
Cleared:
  /home/user/.jmri-cli/completion_cache/system.json
  /home/user/.jmri-cli/completion_cache/roster.json
```

Clearing `throttle_state.json` only affects what `jmri-cli throttle list`
displays locally — it has no effect on JMRI or on any locomotive's actual
state, moving or otherwise. Clearing `shell_history` only affects up/down
arrow recall in future shell sessions. Clearing `completion_cache/` only
affects what Tab suggests next — the next completion attempt just triggers
a fresh live read (see "Shell tab-completion" above).

## `jmri-cli status`

One-call diagnostic: is JMRI reachable, what version is it, and what state is
each power system in. No side effects — this is the first thing to run when
something isn't responding.

```bash
$ jmri-cli status
JMRI reachable, version 5.4.0
System              State    Default
------------------  -------  ---------
ohara (turnouts)    OFF
raijin (tracks)     OFF      yes
taya (accessories)  OFF
zou (test)          OFF
```

Systems are sorted alphabetically by name.

## `jmri-cli version` / `jmri-cli about`

Local package info only — no JMRI contact, works even if JMRI is unreachable.

`version` prints just the installed `jmri-cli` package version, bare, for
scripting or support requests:

```bash
$ jmri-cli version
1.2.0
```

`about` prints the same info shown in the interactive shell's welcome
banner (name, version, repo URL) as a one-shot command:

```bash
$ jmri-cli about
jmri-cli v1.2.0 (https://github.com/HO44-PROJECT/MrJ-JMRI-MCP)
```

A `+dev` suffix (e.g. `1.2.0+dev`) means this is an editable dev install
(`pip install -e`/`uv sync`) rather than a real release — the version
number alone is the last release it was installed from, not a guarantee
the code matches it (a dev checkout can have local, uncommitted changes).
This is also why the interactive shell's own startup banner shows the
same suffix when run from a dev checkout.

## `jmri-cli session-start` / `session-end`

Composite session bookends. Both take no arguments. Both sequence
`throttle engine-start`/`throttle engine-stop` internally, which hold/release
locomotives — so like every other throttle command, **these require the
interactive shell** (see "Interactive shell" above); a plain one-shot
invocation is refused before either touches JMRI.

`session-start`: `power on` (every DCC system restored), then `throttle
engine-start` (every locomotive in `state.py`'s local touched-address
cache woken up — forward, lights on). With an empty cache, reduces to
just powering on.

`session-end`: `throttle stop` (every cached locomotive ramped to a
stop), then `throttle engine-stop` (faced forward, lights off,
released), then `power off` (every DCC system cut) — strictly in that
order, so power is never cut while a locomotive might still be moving.
One locomotive failing doesn't abort the rest of the sequence, but a
warning is printed and the exit code is 1 if anything failed to confirm.
With an empty cache, reduces to just powering off.

```bash
$ jmri-cli session-start
DCC++ Ohara         ON
DCC++ Raijin        ON
address=3 started (forward, 3 light function(s) on)

$ jmri-cli session-end
address=3 stopped (forward, lights off, released)
DCC++ Ohara         OFF
DCC++ Raijin        OFF
```

## `jmri-cli power` / `power status`

Show the power state of every system, sorted alphabetically by name, as a
table with a `SystemID` column (the connection prefix, e.g. `O`/`Z`/`T`/`R`
— the same value to pass as `acquire`'s `--prefix`) and a `Default` column
marking which one JMRI treats as its default. No side effects. Bare
`jmri-cli power` is identical to `jmri-cli power status`.

```bash
$ jmri-cli power
SystemID  System              State    Default
--------  ------------------  -------  ---------
O         ohara (turnouts)    OFF
R         raijin (tracks)     OFF      yes
T         taya (accessories)  OFF
Z         zou (test)          OFF
```

The name shown is JMRI's connection name verbatim — if the user has added
a parenthetical in JMRI's own connection setup (e.g. `"zou (test)"`,
`"raijin (tracks)"`), it prints as part of the name unchanged, since
that's the only place JMRI records a connection's purpose (see issue #24
and `docs/architecture.md`).

### Sorting: `jmri-cli power by<column>`

Same `by<column>` sibling-subcommand pattern as `roster` below.

| Subcommand      | Sorts by                |
| --------------- | ------------------------ |
| `power byid`    | SystemID (connection prefix) |
| `power byname`  | System name (default)    |
| `power bystate` | State                    |

```bash
$ jmri-cli power byid
SystemID ▼  System              State    Default
----------  ------------------  -------  ---------
O           ohara (turnouts)    OFF
R           raijin (tracks)     OFF      yes
T           taya (accessories)  OFF
Z           zou (test)          OFF
```

## `jmri-cli power get [system]`

Print one system's power state as a bare `ON`/`OFF`/`UNKNOWN`/`IDLE` — no
table, just the word, meant for scripting/voice ("is Ohara on?"). `[system]`
is fuzzy (name/prefix/fragment, case-insensitive); omit it to check the
default system.

```bash
$ jmri-cli power get ohara
OFF
```

## `jmri-cli power find [system]`

Resolve a system name/prefix/fragment to its full state — like `power get`
but a richer one-line summary (`name=... prefix=... state=... default=...`)
rather than a bare state word, matching `turnout find`/`roster find`'s
style. Errors (ambiguous or unknown) exactly like `power get`.

```bash
$ jmri-cli power find ohara
name=DCC++ Ohara prefix=O state=ON default=no
```

## `jmri-cli power findr <regex>` / `power findg <glob>`

List every power system whose name matches a pattern — a filtered `power
status`-style table. Zero matches is not an error, just
`No power systems match '<pattern>'`. Same regex (`re.search`,
case-insensitive) vs. glob (`fnmatch`, case-insensitive) split as
`roster findr`/`findg`.

```bash
$ jmri-cli power findr '^DCC\+\+ O'
System            State    Default
----------------  -------  ---------
DCC++ Ohara       ON

$ jmri-cli power findg 'DCC*'
System              State    Default
------------------  -------  ---------
DCC++ Ohara         ON
DCC++ Raijin        ON       yes
DCC++ Zou           ON
```

## `jmri-cli power default`

Print which system JMRI treats as the default (the one used when no system
is specified elsewhere).

```bash
$ jmri-cli power default
raijin (tracks)
```

## `jmri-cli power on [system]` / `power off [system]`

Turn a system's power on or off, or **every** system if `[system]` is
omitted — `power off` with no target is the layout-wide emergency stop,
since cutting power stops every locomotive regardless of who's driving it.
**This writes to JMRI** — on real DCC++ hardware, this actuates a physical
relay for each targeted system.

```bash
$ jmri-cli power on zou
System    State    Default
--------  -------  ---------
zou       ON

$ jmri-cli power off
System              State    Default
------------------  -------  ---------
ohara (turnouts)    OFF
raijin (tracks)     OFF      yes
taya (accessories)  OFF
zou (test)          OFF
```

Each targeted system is re-read ~1s after the command and confirmed, because
JMRI/DCC++'s immediate POST response is transient/unreliable (see
[CLAUDE.md](../CLAUDE.md)). If any system's observed state doesn't confirm
the request, the command prints a warning to stderr and exits with code 1 —
it never silently reports success.

Safe to run repeatedly with the same state, including right after another
`power on`/`power off` already set it: current state is checked first, and
if it already matches the request, nothing is sent to JMRI at all for that
system. This isn't just an optimization — re-POSTing a state JMRI already
reports is a real JMRI/DCC++ bug on this installation that knocks the system
into UNKNOWN instead of no-opping, which is awkward to recover from.

## `jmri-cli roster` / `roster list`

List every locomotive in JMRI's roster: DCC address, name, road, model, DCC
system, and max speed, as a sorted table. No side effects. Empty road/model
print as `-` (the user never filled them in in JMRI — not an error). Bare
`jmri-cli roster` is identical to `jmri-cli roster list`, sorted by name by
default.

```bash
$ jmri-cli roster
  Address  Name ▼       Road                            Model    DCC system    Max speed %
---------  -----------  ------------------------------  -------  ------------  -----------
        2  141R         Mikado 141 R                    8273     DCC++ Raijin  100
        3  Corentine    Locotender 030T                 63338    DCC++ Raijin  100
        4  Autorail     Railcar                         4185A    DCC++ Raijin  100
        8  Boite à Sel  -                                -       DCC++ Taya    20
```

`DCC system` is the full name of the command station this locomotive is
normally driven through, resolved from a `DccSystem` Roster Entry Attribute
set in PanelPro (Roster Entry → Edit → Attributes tab) if present. Most
locos don't have this attribute set (a single-command-station layout
doesn't need it) — those still show a system, JMRI's own default one
(`DCC++ Raijin` above), since the locomotive is actually driven through it
either way; only a failed default-system lookup falls back to `-`. An
unrecognized prefix just shows the bare prefix instead of a name.

`Max speed %` is the roster's `maxSpeedPct` field (PanelPro's Roster Entry
editor calls this "Throttle Speed Limit"), defaulting to 100 (no
restriction) when unset. `throttle speed` scales requested percentages by
this limit — see `jmri-cli throttle speed` below.

### Sorting: `jmri-cli roster by<column>`

Every column is sortable via a `by<column>` sibling subcommand, in place of
a `--sort` flag — this project's CLI favors natural-language-shaped verbs
(`turnout close`/`throw`, `light on`/`off`) over computer-science-flavored
options. The sorted column is marked with a `▼` in the header.

| Subcommand        | Sorts by         |
| ------------------ | ---------------- |
| `roster byname`     | Name (default)    |
| `roster bydcc`       | DCC address       |
| `roster byroad`      | Road name         |
| `roster byroadnumber`| Road number       |
| `roster bymanufacturer` | Manufacturer   |
| `roster bymodel`     | Model             |
| `roster byowner`     | Owner             |
| `roster bydate`      | Last-modified date|
| `roster bygroup`     | Roster group      |
| `roster bydccsystem`  | DCC system       |

```bash
$ jmri-cli roster bydcc
  Address ▼  Name         Road                            Model    DCC system    Max speed
-----------  -----------  ------------------------------  -------  ------------  -----------
          2  141R         Mikado 141 R                    8273     DCC++ Raijin  100
          3  Corentine    Locotender 030T                 63338    DCC++ Raijin  100
          4  Autorail     Railcar                         4185A    DCC++ Raijin  100
          8  Boite à Sel  -                                -       DCC++ Taya    20
```

## `jmri-cli roster find <name-or-address>`

Resolve a locomotive name **or DCC address** to its roster entry — fuzzy,
case- and accent-insensitive for names (exact match first, then an
unambiguous partial match); a purely numeric argument matches the `address`
field directly instead (always exact, never ambiguous, since addresses are
unique). This is the fast path to confirm what a name/address resolves to
before feeding it to `throttle`.

```bash
$ jmri-cli roster find autorail
address=4 name=Autorail road=Railcar road_number=ET 90 02 manufacturer=Roco model=4185A owner=DB modified=2023-12-30T17:06:47.954+00:00 groups=- dcc_system=DCC++ Raijin max_speed_percent=100%

$ jmri-cli roster find 4
address=4 name=Autorail road=Railcar road_number=ET 90 02 manufacturer=Roco model=4185A owner=DB modified=2023-12-30T17:06:47.954+00:00 groups=- dcc_system=DCC++ Raijin max_speed_percent=100%

$ jmri-cli roster find tgv
Error: Unknown locomotive 'tgv'. Available: 141R, Autorail, Boite à Sel
```

A name matching more than one entry (e.g. `"a"`) is reported as an
`Ambiguous locomotive` error listing every match, rather than guessing one.
On a layout with a large roster/turnout/light/sensor list, this list is
capped at 15 entries (`"..., ... (+N more)"`) so an `Unknown`/`Ambiguous`
error stays a short, readable line rather than a full inventory dump — see
`docs/architecture.md`'s i18n section.

## `jmri-cli roster findr [by<column>] <regex>` / `roster findg [by<column>] <glob>`

Unlike `roster find` (exactly one result, or an error), `findr`/`findg` list
**every** roster entry whose name matches a pattern — a filtered `roster
list`, sorted by name by default (marked with the same `▼` chevron) unless a
`by<column>` word (same choices as `roster by<column>` above) is given right
before the pattern, e.g. `roster findr bydcc '^auto'`. Zero matches is not
an error, just an empty-looking result printed as `No roster entries match
'<pattern>'`.

- `findr <regex>`: a case-insensitive Python regular expression, matched
  with `re.search` (so it doesn't need to match the whole name — `auto`
  matches `Autorail` anywhere in the string, `^auto` anchors to the start).
  An invalid regex is reported as `Error: Invalid regex ...`, exit code 1.
- `findg <glob>`: a case-insensitive shell-style glob (`*`, `?`, `[...]`),
  matched against the whole name with `fnmatch`.

```bash
$ jmri-cli roster findr '^auto'
  Address  Name ▼    Road     Road #    Manufacturer  Model  Owner  Modified                      Groups
---------  --------  -------  --------  ------------  -----  -----  ----------------------------  ------
        4  Autorail  Railcar  ET 90 02  Roco          4185A  DB     2023-12-30T17:06:47.954+00:00  -

$ jmri-cli roster findg 'boite*'
  Address  Name ▼       Road  Road #  Manufacturer  Model  Owner  Modified                      Groups
---------  -----------  ----  ------  ------------  -----  -----  ----------------------------  ------
        8  Boite à Sel  -     -       -             -      -      2025-07-01T23:30:58.695+00:00  -
```

## `jmri-cli roster functions <name-or-address>`

List a locomotive's user-labeled decoder functions — the names the user
typed into JMRI's own roster editor (PanelPro's Roster Entry, Function
Panel). Resolves `<name-or-address>` the same way as `roster find` (name,
fragment, or DCC address). Most locos have no labels set at all (JMRI always
has 29 possible slots, F0-F28, per loco — only the ones the user actually
named are shown); that's reported plainly, not as an error.

```bash
$ jmri-cli roster functions autorail
Autorail (address=4)
Function    Label
----------  -----------------
F0          Lumières avant
F1          Lumières cabine
F2          Lumières arrières

$ jmri-cli roster functions 2
141R (address=2)
  no labeled functions
```

Use this to find the right F-number for `throttle on`/`throttle off` when
the user names a function by what it does ("the rear lights") instead of a
number — `throttle on`/`off` can also match a label fragment directly (see
below), so this is mainly for confirming what's available.

## `jmri-cli throttle` / `throttle list`

Print last-known speed/direction/functions for every locomotive this CLI has
touched. **Speed/direction/functions read a local cache, not live JMRI
state** — see "Why `throttle` has a local cache" below. Empty until at least
one `throttle speed`/`forward`/`reverse`/`on`/`off`/etc has been run. Bare
`jmri-cli throttle` is identical to `jmri-cli throttle list`.

The **Name** column is the one exception: it's resolved from a live roster
lookup (one HTTP call per invocation) so it's accurate even for a locomotive
this CLI hasn't touched yet. It shows `-` for an address with no matching
roster entry, and falls back to `-` for every row (with a warning on
stderr, not a failing command) if JMRI is unreachable when the lookup runs.

```bash
$ jmri-cli throttle
No locomotives touched yet by this CLI. Run e.g. `jmri-cli throttle speed <loco> <value>` first.

$ jmri-cli throttle speed 3 40 --hold 5
address=3 speed=0%
$ jmri-cli throttle
  Address  Name    Speed    Direction    Functions on    DCC system
---------  ------  -------  -----------  --------------  ------------
        3  Diesel  0%       forward      -               DCC++ Raijin
```

Like `roster list`'s, the **DCC system** column shows the full name of the
command station this locomotive's `DccSystem` roster attribute names. Most
locos don't have this attribute set — those still show a system, JMRI's own
default one (`DCC++ Raijin` above), since that's what actually drives them;
a failed default-system lookup is the only case that falls back to `-`.

### Why `throttle` has a local cache

A throttle only means anything on the JMRI connection that acquired it, and
JMRI releases it the instant that connection closes (verified live, see
[CLAUDE.md](../CLAUDE.md)) — including the shell's own connection once you
exit. That means there is no live per-address state left to query back from
JMRI between two separate `jmri-cli` invocations, or after a shell session
ends. `~/.jmri-cli/throttle_state.json` is this CLI's own memory of what it
last saw for each address; it's a convenience cache, not a source of truth —
another client (a JMRI panel, an MCP session) changing a loco's speed won't
be reflected here until the next `jmri-cli throttle ...` command touches
that address again and resyncs from JMRI's own reply.

See "`jmri-cli cache`" below for the exact file path and how to clear it.

## `jmri-cli throttle find <loco>`

Resolve a locomotive name/fragment/address to its roster identity and
last-known throttle state, `roster find`-style. **Read-only** — resolves via
the roster (same tolerant matching as `roster find`, plus a second roster
lookup for the Name field) and reads the same local cache as `throttle
list` for speed/direction/functions, so those show `-` for a locomotive
this CLI hasn't touched yet, even if it's actually moving under JMRI/another
client's control (see "Why `throttle` has a local cache" above).

```bash
$ jmri-cli throttle find autorail
address=4 name=Autorail speed=- direction=- functions_on=- dcc_system=DCC++ Raijin
```

## `jmri-cli throttle findr <regex>` / `throttle findg <glob>`

List every roster locomotive whose name matches a pattern — a filtered
`throttle list`-style table (cached state, same caveat as `throttle find`
above; Name comes directly from the already-fetched roster match, not a
second lookup). Zero matches is not an error, just
`No roster entries match '<pattern>'`. Same regex (`re.search`,
case-insensitive) vs. glob (`fnmatch`, case-insensitive) split as
`roster findr`/`findg`.

```bash
$ jmri-cli throttle findr '^auto'
  Address  Name      Speed    Direction    Functions on    DCC system
---------  --------  -------  -----------  --------------  ------------
        4  Autorail  -        -            -               DCC++ Raijin

$ jmri-cli throttle findg 'Auto*'
  Address  Name      Speed    Direction    Functions on    DCC system
---------  --------  -------  -----------  --------------  ------------
        4  Autorail  -        -            -               DCC++ Raijin
```

## `jmri-cli throttle acquire [loco] [--prefix P]`

**Requires the interactive shell** (see "Interactive shell" above) — refused
one-shot, since a one-shot connection would just release the throttle again
the instant the command returns. Inside the shell, acquires a loco (by name,
fragment, or DCC address) on the shell's shared connection and prints its
reported speed/direction; the throttle stays held for every later command
in the same session, until you `release` it or exit the shell (which
releases everything automatically — see "Interactive shell" above).
`--prefix` targets a specific command station (e.g. `R` for DCC++ Raijin)
when more than one is connected. With no `loco`, acquires every locomotive
in `state.py`'s local touched-address cache.

```
jmri> throttle acquire 3
address=3 speed=0.0 forward=True (acquired)

jmri> throttle acquire 8
address=8 speed=0.0 forward=True (acquired) system=DCC++ Taya
```

The trailing `system=<name>` appears only when the acquisition targeted a
command station OTHER than JMRI's default one (an explicit `--prefix`, or
the loco's own `DccSystem` roster attribute) — omitted on the common
single-station case, same convention as `throttle speed` below.

## `jmri-cli throttle release [loco]`

**Requires the interactive shell.** Releases a loco this shell's connection
actually holds — with no `loco`, releases every locomotive currently held
(same safe turn-off-then-settle-delay sequence exiting the shell uses, see
"Interactive shell" above). Releasing something never acquired on this
connection is a no-op print, not a JMRI round-trip.

```
jmri> throttle release 3
address=3 released
```

## `jmri-cli throttle speed <loco> [speed_percent] [--rampup S] [--rampdown S] [--hold S]`

**Requires the interactive shell.** Get or set a loco's speed. With
`speed_percent` given (0-100, or negative — see below), acquires the loco
(if not already held) on the shell's shared connection and sets its speed.
With `speed_percent` omitted, it's a read: acquires the loco (which resyncs
on JMRI's real current speed) and prints it without sending any speed
command.

```
jmri> throttle speed 3 40
address=3 speed=40% direction=forward

jmri> throttle speed 3
address=3 speed=40%
```

`speed_percent` is always relative to the loco's own configured maximum
(its roster's `max_speed_percent`/"Throttle Speed Limit", see `roster
list` above), matching PanelPro's own throttle slider convention: `speed 8
100` on a loco limited to 20% moves it at 20% of the raw decoder ceiling,
not 100% of it — most locos have no limit set, in which case this is a
no-op. The printed line also appends `system=<name>` whenever the
locomotive is driven through a command station other than JMRI's default
one, same convention as `throttle acquire`.

### `--rampup`/`--rampdown`

Ramp linearly to the target speed (or down to 0 for `--rampdown`) over the
given number of seconds instead of jumping instantly. Both flags can be used
together (ramp up, hold, ramp down) or independently.

### `--hold`: run a timed ramp/hold/auto-stop in the background

Without `--hold`, `speed`/`forward`/`reverse` set the target and return
immediately — the shell's connection keeps the loco at that speed
indefinitely, same as any other value it holds, until you change it again,
`stop`/`release` it, or exit the shell.

With `--hold S`, the command instead starts a ramp/hold/auto-stop sequence
**in the background** and returns immediately with a "started" line — a
blocking wait would freeze the shell prompt for the hold's entire duration:

```
jmri> throttle speed 3 40 --hold 30
address=3 speed=40% direction=forward (holding 30s, then auto-stop)
jmri>
```

The prompt is available again right away; the ramp, hold, and auto-stop
keep running underneath. No further message is printed when the hold
actually ends — the "(holding Ns, then auto-stop)" line is the only
acknowledgement.

A new `--hold` on the same loco **supersedes** any hold already running for
it — the old sequence is cancelled (ramping back to 0 first, same as a
Ctrl-C mid-hold) and the new one takes over, rather than the two racing
each other. Exiting the shell (or `session-end`) waits for every still-
pending hold to finish before releasing anything, so a hold is never cut
short by shutdown.

`throttle release` does **not** wait for or cancel a pending hold on that
address — it just releases whatever this connection currently holds, right
away. If you chain a hold and a release on the same line (`throttle speed
3 40 --hold 5; throttle release 3`), the release runs immediately, before
the hold's 5 seconds are up, and the hold's own speed command then fails
once it tries to act on the now-released throttle. Put an explicit `wait`
between them to run the release only after the hold completes:

```
jmri> throttle speed 3 40 --hold 5; throttle wait 3; throttle release 3
```

See "Interactive shell" above for `wait`'s full behavior.

### Negative `speed_percent` is a direction-toggle shorthand, not emergency stop

`throttle speed 3 -40` means "flip whichever direction the loco is
currently facing, then go at 40%" — a pure CLI convenience, resolved
entirely client-side into a direction flip plus a normal `speed=0.4`
command. It's a **toggle relative to the loco's current direction**, not
an absolute "always reverse": if the loco is already reverse, `-40` flips
it back to forward. A positive value never touches direction, whatever it
currently is — this is what keeps `forward`/`reverse` meaningful as their
own separate commands. This is **not** related to JMRI's real
emergency-stop sentinel (`speed=-1.0`, sent only by `throttle estop`,
below) — the two never share a code path, so there's no risk of a
negative speed value accidentally triggering a decoder e-stop.

## `jmri-cli throttle stop [loco] [--rampdown S]`

Controlled stop (speed 0) of one loco, or **every locomotive this CLI's
local cache knows about** if `[loco]` is omitted — the CLI's own "stop
everything I've driven" primitive, mirroring `power off`'s "no target =
everything" pattern. Different from `estop` below — this is a normal speed
command, not JMRI's decoder emergency stop. Same "loco optional, defaults to
`state.py`'s local touched-address cache" pattern as `on`/`off`/`forward`/
`reverse`/`engine-start`/`engine-stop` (see below): with no `[loco]`, this
always falls back to that cache whether run one-shot or from the shell —
not mandatory inside the shell.

```bash
$ jmri-cli throttle stop 3
address=3 stopped

$ jmri-cli throttle stop
address=3 stopped
address=7 stopped

$ jmri-cli throttle stop 3 --rampdown 5
address=3 stopped
```

**Known limitation**: with no `[loco]`, this only reaches addresses the
local cache knows about (i.e. ones this CLI has already touched this
session or a previous one) — a locomotive only ever driven from a JMRI
panel or another client is out of reach here, same limitation any
cache-driven CLI command has. Use `power off` to cut power to the whole
layout regardless of who's driving.

## `jmri-cli throttle estop [loco]`

Emergency stop: JMRI's decoder e-stop command (`speed=-1.0`), not just
speed 0. Use for safety-critical stops. Same "loco optional, defaults to
`state.py`'s local touched-address cache" pattern as `stop`/`on`/`off`/
`forward`/`reverse`/`engine-start`/`engine-stop`: with `[loco]` omitted,
every locomotive in that cache is emergency-stopped, whether run one-shot
or from the shell — not mandatory inside the shell.

```bash
$ jmri-cli throttle estop 3
address=3 emergency-stopped

$ jmri-cli throttle estop
address=3 emergency-stopped
address=7 emergency-stopped
```

## `jmri-cli throttle forward [loco]` / `throttle reverse [loco]` `[--rampup S] [--rampdown S] [--hold S]`

Acquire a loco (if not already held) on a fresh connection, set its
direction, print the direction JMRI actually reports back, then close the
connection. `forward`/`reverse` are the loco's own decoder-wired notion of
front/back, not compass direction. Safe to call repeatedly with the same
direction — same no-op/cache behavior as `speed`/`stop`/`estop` (see below).

With `[loco]` omitted, applies to **every locomotive `state.py`'s local
cache knows about** — same "loco optional, defaults to everything" pattern
as `stop`/`on`/`off`/`engine-start`/`engine-stop`, not mandatory inside the
shell either. Each targeted loco is handled independently, so one failing
(or requiring `--hold`, see below) doesn't stop the rest.

```bash
$ jmri-cli throttle reverse 3
address=3 direction=reverse

$ jmri-cli throttle reverse 3 --rampup 5 --hold 30 --rampdown 5
address=3 direction=reverse

$ jmri-cli throttle forward
address=3 direction=forward
address=7 direction=forward
```

If the loco is **moving** when a direction flip is requested, it's ramped
down to 0 first (using `--rampdown` if given, else instantly), the direction
is flipped, then it's ramped back up to the speed it was at before the flip
(using `--rampup` if given, else instantly) — never an instant in-place
direction reversal at speed. If the loco is **stationary**, `--rampup`/
`--rampdown` are accepted but inert: it's a pure direction change, same as
before this feature existed.

Mandatory `--hold` applies here too, but only once a loco is confirmed
moving (checked after its own acquire, since that's the only way to know
its current speed) — a `forward`/`reverse` on a stationary loco never
requires `--hold`. With `[loco]` omitted and multiple cached addresses,
`--hold` is required if **any** of them turns out to be moving; a moving
loco missing `--hold` is reported and skipped without aborting the others.

## `jmri-cli throttle on [loco] [function]` / `throttle off [loco] [function]`

Turn one or more decoder functions on or off. `[function]` may be a bare
number (`0`-`28`), the same number `F`-prefixed and case-insensitive
(`F0`/`f0` — the exact form TAB-completion offers and this command's own
output prints, so typing one back always works), a fragment of a
roster-set function label (e.g. `"phares"` matches a label containing it),
or **omitted entirely to act on every labeled function for this loco**.
There is no F0-is-headlight fallback: F-number meaning is decoder/roster-
specific, not a protocol guarantee — a loco with no labeled functions and
no function number given is a clear error asking for one, not a guess.

With `[loco]` also omitted, applies to **every locomotive `state.py`'s
local cache knows about** — same "loco optional, defaults to everything"
pattern as `stop`/`forward`/`reverse`/`engine-start`/`engine-stop`, not
mandatory inside the shell either. `[function]` (a number, a label
fragment, or omitted for every labeled function) is applied identically to
each targeted address; one address failing doesn't stop the rest.

```bash
$ jmri-cli throttle on 3 1
address=3 F1=on

$ jmri-cli throttle on autorail
address=4 F0=on
address=4 F1=on
address=4 F2=on

$ jmri-cli throttle on 141r
Error: 141R (address=2) has no labeled functions in JMRI's roster — specify a function number, e.g. `throttle on 2 0`

$ jmri-cli throttle on
address=4 F0=on
address=4 F1=on
address=4 F2=on
address=7 F0=on
```

Out-of-range numbers (outside 0-28) are rejected locally without contacting
JMRI. Safe to call repeatedly with the same state — same no-op/cache
behavior as `speed`/`stop`/`estop`/`forward`/`reverse`.

### `--lights-only`: every light-labeled function, not just F0

`throttle on [loco] --lights-only` / `throttle off [loco] --lights-only`
restricts the "no function given" lookup to functions whose roster label
matches a light keyword (light/lamp/headlight, lumière/feu/lampe/phare,
case-/accent-insensitive) instead of every labeled function. This is the
CLI equivalent of the MCP server's `set_loco_lights` tool — and, combined
with `[loco]` omitted, of `set_all_locos_lights`: `throttle on --lights-only`
with no loco turns on every light-labeled function for **every locomotive
this CLI's local cache knows about** in one call, looping the same cache
(`~/.jmri-cli/throttle_state.json`) that `throttle stop` with no loco uses.

```bash
$ jmri-cli throttle on autorail --lights-only
address=4 F0=on
address=4 F1=on
address=4 F2=on

$ jmri-cli throttle on --lights-only
address=4 F0=on
address=4 F1=on
address=4 F2=on
address=8 has no light-labeled functions in JMRI's roster — skipped
```

If the Autorail also had a non-light-labeled function (e.g. F3="Klaxon"),
plain `throttle on autorail` (no flag) would switch it too; `--lights-only`
leaves it untouched. A locomotive with no light-labeled functions at all is
skipped with a note (not a hard failure) when acting on every touched
locomotive, or an explicit error when a single `[loco]` is named — same
"ask rather than guess" behavior as the unfiltered case. Ignored on a bare
function number, which is always explicit regardless of its label.

## `jmri-cli throttle engine-start [loco] [--prefix P]`

Wake up one locomotive, or **every locomotive this CLI's local cache
knows about** if `[loco]` is omitted: acquire the throttle, set forward
(only if not already), turn on every light-labeled function — the CLI
equivalent of the MCP server's `prepare_locomotive` tool. Does not change
speed; follow with `throttle speed <loco> <percent>` if it should also
move. Deliberately named "engine start", not "power on" — `power on/off`
already means DCC system power (the whole layout, everyone's locomotives),
a completely different concept from one locomotive's own throttle/lights.

Same "loco optional, defaults to everything" pattern as `engine-stop`
(see below): with no `[loco]`, this always falls back to `state.py`'s
local touched-address cache, whether run one-shot or from the shell — not
mandatory in the shell, unlike plain `throttle stop`. `--prefix` only
makes sense targeting one specific `[loco]`; with `[loco]` omitted it's
applied identically to every cached address, which is rarely what you
want — leave it unset in that case.

```bash
$ jmri-cli throttle engine-start 3
address=3 started (forward, 3 light function(s) on)

$ jmri-cli throttle engine-start
address=3 started (forward, 3 light function(s) on)
address=7 started (forward, 0 light function(s) on)
```

## `jmri-cli throttle engine-stop [loco]`

Put one locomotive to rest, or **every locomotive currently known** if
`[loco]` is omitted — the CLI equivalent of the MCP server's
`park_locomotive`/`park_all_locomotives` tools. Same "loco optional,
defaults to everything" pattern as plain `throttle stop` (see above), and
the same naming rationale as `engine-start` above: deliberately not
"power off", to avoid any confusion with `power off`'s DCC-system-wide
meaning. Each locomotive is ramped down to a stop, faced forward, has
every light-labeled function turned off, and is released. Unlike plain
`throttle stop`, this also faces each loco forward, kills its lights, and
releases it; use plain `throttle stop` for a mid-run pause instead.
Rampdown duration scales with each loco's speed at the moment this is
called (shorter for an already-slow/stopped loco, capped at 3s at full
speed) — there is no `--rampdown` flag here, it's automatic.

Unlike plain `throttle stop`, `[loco]` is **not** mandatory inside the
interactive shell: with no `[loco]`, it always falls back to `state.py`'s
local touched-address cache (`~/.jmri-cli/throttle_state.json`, the same
list bare `throttle` prints) whether run one-shot or from the shell —
that disk-persisted cache, not the shell's own in-memory acquired
throttles, is what "every known locomotive" means, and it survives shell
restarts too.

```bash
$ jmri-cli throttle engine-stop 3
address=3 stopped (forward, lights off, released)

$ jmri-cli throttle engine-stop
address=3 stopped (forward, lights off, released)
address=4 stopped (forward, lights off, released)
```

Safe to call on a locomotive this CLI process never acquired — the
ramp/direction step is skipped (nothing to stop), but the lights-off and
release steps still run. If no locomotive has been touched yet and
`[loco]` is omitted, prints a note and exits 0.

## `jmri-cli throttle wait [loco]`

**Requires the interactive shell.** Blocks until a pending `--hold`
background sequence finishes — for one locomotive if `[loco]` is given, or
for every locomotive with a hold currently pending if it's omitted. A
no-op (returns immediately) if nothing is pending for the given target.

This is the only supported way to sequence a `--hold` and a following
command in a `;`-chained batch: `--hold` schedules its ramp/hold/auto-stop
as a background task and returns immediately (see "`--hold`" under
`throttle speed` above), so without an explicit `wait` a following command
on the same line races it instead of running after it.

```
jmri> throttle speed 3 40 --hold 5; throttle wait 3; throttle release 3
address=3 speed=40% direction=forward (holding 5s, then auto-stop)
address=3 released
```

`wait` itself prints nothing on success — it silently blocks, then returns,
so the next command's own output is the next thing printed (here, `release`'s
line, only after the hold has actually ramped back down to 0 in the
background).

## `jmri-cli throttle sniff [-a N ...] [--show-pong]`

Opens a WebSocket connection and prints every JMRI message it receives,
timestamped, until Ctrl-C — a live protocol dump for debugging. With no
`-a`/`--address`, it only sees `hello`/`pong` and whatever this same
connection triggers. Pass `-a`/`--address` (repeatable) to also acquire
those locos first: JMRI then pushes every state change on them from *any*
client (another `jmri-cli`/MCP session, a JMRI panel, another throttle
app) to this connection too, so you can watch what's actually happening
on the layout in real time, not just what this one connection does.

Keepalive `pong` messages are hidden by default — they fire every few
seconds regardless of layout activity and carry no information; pass
`--show-pong` to include them anyway. Throttle messages' 69 function-key
fields (`F0`-`F68`, almost always `false`) are collapsed to a single
`functions_on` list of the ones actually on (omitted entirely if none are),
so the field that changed isn't buried in noise.

```bash
$ jmri-cli throttle sniff -a 3
Listening for JMRI messages, Ctrl-C to stop...
[13:35:56.183] throttle: {"address": 3, "speed": 0.0, "forward": true, "speedSteps": 126, "clients": 1, "rosterEntry": "Autorail", "name": "sniff3", "throttle": "sniff3"}
(acquired address=3 for observation)
[13:35:58.201] throttle: {"clients": 2, "name": "sniff3", "throttle": "sniff3"}
[13:35:58.203] throttle: {"speed": 0.25, "name": "sniff3", "throttle": "sniff3"}
```

That `speed: 0.25` line above came from a *different* `jmri-cli throttle
speed 3 25` run concurrently in another terminal — this is JMRI's
cross-connection push in action (see [architecture.md](architecture.md)).

`stop`, `estop`, `speed`, `forward`/`reverse`, and `on`/`off` are all safe to
call repeatedly with the same target state — JMRI sends no reply at all when
the requested value already matches the current one, and the client checks a
live local cache of the throttle's state before sending, so a repeat call
reports the same result immediately instead of hanging until timeout. That
cache is kept fresh by JMRI itself: it pushes every throttle state change to
all connections holding the same address, not only the one that made the
change, so this also correctly reflects a speed/direction/function change
made by another client (a JMRI panel, another `jmri-cli`/MCP session) —
see [architecture.md](architecture.md) for the wire-level detail. (This is
JMRI's own live-push cache inside `jmri_ws.py`, distinct from the
`~/.jmri-cli/throttle_state.json` local file described above — the former
lives only within one connection's lifetime, the latter persists across CLI
invocations.)

## Top-level shortcuts: `jmri-cli acquire` / `release` / `speed` / `stop` / `estop` / `forward` / `reverse` / `engine-start` / `engine-stop` / `function-on` / `function-off` / `wait`

The everyday throttle verbs are also available directly at the top level,
without the `throttle` prefix — `jmri-cli speed 3 40` is exactly
`jmri-cli throttle speed 3 40`, same parser, same function, same output,
same rules (mandatory `--hold` outside the shell, ramping, no-op/cache
behavior, `[loco]`-optional cache fallback where the underlying command has
one, shell-only restriction for `release`/`wait`). Each shortcut is a
straight mirror of its `throttle <verb>` form, so everything documented
above for that verb applies unchanged:

```bash
$ jmri-cli acquire 3
address=3 speed=0.0 forward=True (acquired)

$ jmri-cli release 3
address=3 released

$ jmri-cli speed 3 40 --hold 5
address=3 speed=0%

$ jmri-cli stop 3
address=3 stopped

$ jmri-cli estop 3
address=3 emergency-stopped

$ jmri-cli forward 3
address=3 direction=forward

$ jmri-cli engine-start 3
address=3 started (forward, 3 light function(s) on)

$ jmri-cli engine-stop 3
address=3 stopped (forward, lights off, released)

$ jmri-cli function-on 3 F0
address=3 F0=on

$ jmri-cli function-off 3 F0
address=3 F0=off
```

```
jmri-cli> speed 3 40 --hold 5; wait 3; release 3
address=3 speed=40% direction=forward (holding 5s, then auto-stop)
address=3 released
```

These work identically one-shot and inside the interactive shell (the shell
parses every typed line with this same parser, so no separate wiring was
needed). Bare `on`/`off` are **not** available as top-level shortcuts — bare
`jmri-cli on`/`off` would read ambiguously against the already-existing
`power on`/`power off` group — so function control uses the explicitly named
`function-on [loco] [function]` / `function-off [loco] [function]` instead,
mirroring `throttle on [loco] [function]` / `throttle off [loco] [function]`
exactly (same [loco]-optional selected-locomotive fallback as `stop`/
`forward`/`reverse`, same function-reference resolution — see "Function
reference resolution" below). The full `throttle <verb>` forms keep working
unchanged; the shortcuts are purely additive and listed in their own
`shortcuts:` block under `jmri-cli -h`'s main `commands:` list (and the
shell's own `help`), separate from the command groups so the two aren't
confused. `jmri-cli <shortcut> -h` gives the same full help as the `throttle`
form.

`move` is listed alongside these shortcuts in the shell's own `help`, but
it's not a real argparse command like the others — it only exists as the
shell-only sentence form described under "Sentence syntax" above
(`move <loco> [forward|reverse] [at] <pct> [for D] [up D] [down D]`), and
has no one-shot `jmri-cli move ...` equivalent.

## `jmri-cli light` / `light list`

Show the state of every layout light known to JMRI — depot lighting,
street lamps, signal lamps, etc, wired up in JMRI as their own `light`
objects. **Not** a locomotive's headlight (that's a decoder function, see
`throttle on`/`throttle off` above). No side effects. Bare `jmri-cli light`
is identical to `jmri-cli light list`.

```bash
$ jmri-cli light
System ID    Light ▼         State    Comment    DCC system      Address
-----------  --------------  -------  ---------  ------------  ---------
IL1          Depot Lighting  OFF                 -                     1
IL3          IL3             OFF                 -                     3
IL2          Street Lamps    ON                  -                     2
```

A light with no `userName` set in JMRI prints its raw system name (`IL3`
above) as the label too — not an error, just unlabeled. `System ID` is
JMRI's own internal name, useful when several lights share a similar
`userName` — shown first since it's the stable identifier, with the
(possibly absent/duplicate) friendly name next to it.

`Comment` shows any free text set on the light in PanelPro's own editor —
blank when unset, which is every light above. `DCC system` shows which DCC
connection owns the light, resolved from its system name's leading prefix
character — `-` (not the default system's name) for a JMRI-internal object
with no power connection at all, which is every light above (`IL*`, the
`I` prefix). Unlike `roster list`'s `DCC system` column, there is no
default-system fallback here: a light either belongs to a real connection
or it doesn't. `Address` is the numeric DCC hardware address parsed out of
the rest of the system name (e.g. `1` from `IL1`) — blank when it can't be
parsed as a plain decimal number.

### Sorting: `jmri-cli light by<column>`

Every column is sortable via a `by<column>` sibling subcommand (same
convention as `roster by<column>` above): `light byid` (System ID),
`light byname` (Light, default), `light bystate` (State), `light
bycomment` (Comment), `light bydccsystem` (DCC system), `light byaddress`
(Address — sorts as a string, e.g. `"100"` before `"23"`).

```bash
$ jmri-cli light byid
System ID ▼    Light           State    Comment    DCC system      Address
-------------  --------------  -------  ---------  ------------  ---------
IL1            Depot Lighting  OFF                 -                     1
IL2            Street Lamps    ON                  -                     2
IL3            IL3             OFF                 -                     3
```

## `jmri-cli light find <name>`

Resolve a light name/fragment/system ID to its full state — exactly one
result, or an error if ambiguous/unknown. Same tolerant matching (exact,
then unambiguous fragment) as `roster find`/`turnout find`.

```bash
$ jmri-cli light find "depot"
system_id=IL1 name=Depot Lighting state=OFF comment=- dcc_system=- address=1
```

## `jmri-cli light findr [by<column>] <regex>` / `light findg [by<column>] <glob>`

List every light whose name matches a pattern — a filtered `light
list`-style table, sorted by name by default unless a `by<column>` word
(same choices as `light by<column>` above) is given right before the
pattern. Zero matches is not an error, just `No lights match '<pattern>'`.
Same regex (`re.search`, case-insensitive) vs. glob (`fnmatch`,
case-insensitive) split as `roster findr`/`findg`.

```bash
$ jmri-cli light findr '^Depot'
System ID    Light ▼         State    Comment    DCC system      Address
-----------  --------------  -------  ---------  ------------  ---------
IL1          Depot Lighting  OFF                 -                     1

$ jmri-cli light findg byid 'Street*'
System ID ▼    Light         State    Comment    DCC system      Address
-------------  ------------  -------  ---------  ------------  ---------
IL2            Street Lamps  ON                  -                     2
```

## `jmri-cli light on [name]` / `light off [name]`

Turn a layout light on or off, or **every** light if `[name]` is omitted.
**This writes to JMRI.** Resolves `[name]` the same tolerant way as before
(system name or `userName`, case-insensitive, unambiguous fragment).

```bash
$ jmri-cli light on depot
System ID    Light           State    Comment    DCC system      Address
-----------  --------------  -------  ---------  ------------  ---------
IL1          Depot Lighting  ON                  -                     1
```

The state is re-read after the command and confirmed the same honest way
as `power on`/`off` — if the observed state doesn't match the request (e.g.
a feedback-wired light that didn't actually switch), the command prints a
warning to stderr and exits with code 1.

This bare "every light" behavior is the CLI's formal parity equivalent of
the MCP server's `set_layout_lights` tool — same one-call-covers-everything
semantics, confirmed by a regression test proving both agree against the
same fixture data (see `docs/architecture.md`).

## `jmri-cli turnout` / `turnout list`

Show the state of every turnout known to JMRI, sorted alphabetically by name
(the sorted column marked with a `▼`). No side effects. Bare `jmri-cli
turnout` is identical to `jmri-cli turnout list`.

```bash
$ jmri-cli turnout
System ID    Turnout ▼                       State    Feedback    Comment             DCC system      Address
-----------  ------------------------------  -------  ----------  ------------------  ------------  ---------
OT23         A / Mountain A -> Platform A/B  THROWN   no                              DCC++ Ohara          23
IT100        Layout Turnout A                CLOSED   yes         Yard throat switch  -                   100
IT101        Layout Turnout BL               CLOSED   yes                             -                   101
```

### Sorting: `jmri-cli turnout by<column>`

Every column is sortable via a `by<column>` sibling subcommand (same
convention as `roster by<column>` above): `turnout byid` (System ID),
`turnout byname` (Turnout, default), `turnout bystate` (State),
`turnout byfeedback` (Feedback), `turnout bycomment` (Comment), `turnout
bydccsystem` (DCC system), `turnout byaddress` (Address — sorts as a
string, e.g. `"100"` before `"23"`).

```bash
$ jmri-cli turnout byid
System ID ▼    Turnout                         State    Feedback    Comment             DCC system      Address
-------------  ------------------------------  -------  ----------  ------------------  ------------  ---------
IT100          Layout Turnout A                CLOSED   yes         Yard throat switch  -                   100
IT101          Layout Turnout BL               CLOSED   yes                             -                   101
OT23           A / Mountain A -> Platform A/B  THROWN   no                              DCC++ Ohara          23
```

The "System ID" column is JMRI's own internal name for the turnout (e.g.
`IT100`) — useful for turnouts that were never given a friendly userName in
JMRI, and always accepted anywhere a turnout name is (`find`, `close`,
`throw`). Shown first as the stable identifier.

"DCC system" shows which DCC connection owns the turnout, resolved from its
system name's leading prefix character (`O` → `DCC++ Ohara` above) — `-`
for a JMRI-internal turnout with no power connection (`IT100`/`IT101`, the
`I` prefix). No default-system fallback, unlike `roster list`'s column.
"Address" is the numeric DCC hardware address parsed out of the rest of
the system name (e.g. `23` from `OT23`) — blank when it can't be parsed as
a plain decimal number.

The "Feedback" column ("yes"/"no") reports whether JMRI has a real position
sensor wired to that turnout. **A turnout with `Feedback: no` can show
`State: INCONSISTENT` indefinitely, even at rest with no command pending —
this is that turnout's normal steady state, not a fault.** Verified live
against the user's own layout (2026-07-11): a turnout with no wired sensor
reported INCONSISTENT persistently, while `feedbackMode` alone (JMRI's own
internal setting) was NOT a reliable way to detect this — one turnout was
configured `feedbackMode=DIRECT` (JMRI's "no feedback" mode) yet still had
a real sensor object attached. This column is instead derived directly from
whether JMRI reports an actual sensor for that turnout.

The "Comment" column shows JMRI's own free-text `comment` field for that
turnout (set in PanelPro's turnout table), blank if unset.

## `jmri-cli turnout find <name>`

Resolve a turnout name, userName fragment, or system ID to its full state.
No side effects — same tolerant matching as `close`/`throw` but without
touching anything, mirroring `roster find`.

```bash
$ jmri-cli turnout find IT100
system_id=IT100 name=Layout Turnout A state=CLOSED feedback_sensor=yes comment=Yard throat switch dcc_system=- address=100
```

## `jmri-cli turnout findr [by<column>] <regex>` / `turnout findg [by<column>] <glob>`

Unlike `turnout find` (exactly one result, or an error), `findr`/`findg`
list **every** turnout whose name matches a pattern — a filtered `turnout
list`, same columns, sorted by name by default unless a `by<column>` word
(same choices as `turnout by<column>` above) is given right before the
pattern. Zero matches is not an error, just `No turnouts match
'<pattern>'`. Same regex (`re.search`, case-insensitive) vs. glob
(`fnmatch`, case-insensitive) split as `roster findr`/`findg`.

```bash
$ jmri-cli turnout findr '^Mountain'
No turnouts match '^Mountain'

$ jmri-cli turnout findr byid 'Mountain'
System ID ▼    Turnout                         State    Feedback    Comment    DCC system      Address
-------------  ------------------------------  -------  ----------  ---------  ------------  ---------
OT23           A / Mountain A -> Platform A/B  THROWN   no                     DCC++ Ohara          23
OT25           B / Mountain B -> Platform B    THROWN   no                     DCC++ Ohara          25
OT27           C / Mountain C -> Platform B/C  THROWN   yes                    DCC++ Ohara          27
OT29           D / Viaduc -> Mountain A/B      THROWN   no                     DCC++ Ohara          29

$ jmri-cli turnout findg 'Layout*'
System ID    Turnout ▼          State    Feedback    Comment             DCC system      Address
-----------  -----------------  -------  ----------  ------------------  ------------  ---------
IT100        Layout Turnout A   THROWN   yes         Yard throat switch  -                   100
IT101        Layout Turnout BL  THROWN   yes                             -                   101
IT102        Layout Turnout BR  CLOSED   yes                             -                   102
IT103        Layout Turnout C   CLOSED   yes                             -                   103
```

## `jmri-cli turnout close [name]` / `turnout throw [name]`

Close or throw a turnout, or **every** turnout if `[name]` is omitted.
**This writes to JMRI and can move a physical turnout motor on the real
layout** — omitting `[name]` moves every turnout JMRI knows about, so use it
deliberately. Resolves `[name]` the same tolerant way as before. The verbs
are the natural imperatives `close`/`throw`; the reported *state* still uses
JMRI/PanelPro's own CLOSED/THROWN vocabulary rather than "open"/"closed"
track terminology, which would be ambiguous about which route is which.

```bash
$ jmri-cli turnout throw "layout turnout a"
System ID    Turnout           State    Feedback    Comment             DCC system      Address
-----------  ----------------  -------  ----------  ------------------  ------------  ---------
IT100        Layout Turnout A  THROWN   yes         Yard throat switch  -                   100
```

The state is re-read after the command and confirmed the same honest way
as `power on`/`off`/`light on`/`off` — if the observed state doesn't match
the request, the command prints a warning to stderr and exits with code 1.
If any unconfirmed turnout has `Feedback: no`, an extra note is printed
first clarifying that the command was sent OK and JMRI simply can't confirm
that turnout's real position — not a sign that anything went wrong.

This bare "every turnout" behavior is the CLI's formal parity equivalent of
the MCP server's `set_all_turnouts` tool — same one-call, same-target-state
semantics (not a per-turnout restore), confirmed by a regression test
proving both agree against the same fixture data (see
`docs/architecture.md`).

## `jmri-cli sensor` / `sensor list`

Show the state of every sensor known to JMRI — block occupancy, turnout
motor feedback, utility flags like `ISCLOCKRUNNING`. Read-only: there is no
`sensor set`, since a sensor reports real-world state JMRI detects from its
own hardware inputs, not a command this project should issue. Bare
`jmri-cli sensor` is identical to `jmri-cli sensor list`.

```bash
$ jmri-cli sensor
System ID       Sensor ▼        State
--------------  --------------  --------
ISCLOCKRUNNING  ISCLOCKRUNNING  ACTIVE
RS24            Montagne A int  INACTIVE
RS22            Montagne B      INACTIVE
```

`System ID` is JMRI's own internal name — the same value shown when a
sensor has no `userName` set (e.g. `ISCLOCKRUNNING` above, which has no
friendly label at all).

### Sorting: `jmri-cli sensor by<column>`

Every column is sortable via a `by<column>` sibling subcommand (same
convention as `roster by<column>` above): `sensor byid` (System ID),
`sensor byname` (Sensor, default), `sensor bystate` (State).

## `jmri-cli sensor status <name>` / `sensor find <name>`

Show one sensor's full state. `<name>` matches either JMRI's system name
(`"RS22"`) or its user-friendly `userName` (`"Montagne B"`), case-
insensitive, tolerant of an unambiguous fragment. No side effects. `find`
is an alias for `status`, kept for naming consistency with every other
domain's "resolve one, no side effects" command.

```bash
$ jmri-cli sensor find "montagne b"
name=Montagne B system_id=RS22 state=INACTIVE
```

## `jmri-cli sensor findr [by<column>] <regex>` / `sensor findg [by<column>] <glob>`

List every sensor whose name matches a pattern — a filtered `sensor
list`-style table, sorted by name by default unless a `by<column>` word
(same choices as `sensor by<column>` above) is given right before the
pattern. Zero matches is not an error, just `No sensors match '<pattern>'`.
Same regex (`re.search`, case-insensitive) vs. glob (`fnmatch`,
case-insensitive) split as `roster findr`/`findg`.

```bash
$ jmri-cli sensor findr '^Montagne'
System ID    Sensor ▼        State
-----------  --------------  --------
RS24         Montagne A int  INACTIVE
RS22         Montagne B      INACTIVE

$ jmri-cli sensor findg byid 'Quai*'
System ID    Sensor      State
-----------  ----------  --------
RS26         Quai A int  ACTIVE
RS49         Quai B      INACTIVE
```

## `jmri-cli block` / `block list`

Show the state of every JMRI Layout Block — richer than `sensor`'s block-
occupancy reporting (#16): each block also names the occupancy sensor
driving it, and carries a `value` field JMRI populates from RFID/reporter
hardware when present (usually `None` — the user's layout has no such
hardware). Read-only: there is no `block set`, for the same reason as
`sensor` — occupancy is detected from real-world hardware, not a command
this project should issue. Bare `jmri-cli block` is identical to `jmri-cli
block list`.

```bash
$ jmri-cli block
System ID    Block ▼     State       Sensor    Length    Curvature  Speed    Comment
-----------  ----------  ----------  --------  --------  -----------  -------  ---------
IB1          Montagne A  UNOCCUPIED  RS24        934.24            2  Fifty
IB2          Montagne B  OCCUPIED    RS42       1661.63            1  Sixty
```

`System ID` is JMRI's own internal name (`IB1`, `IB2`, ...) — the same
value shown when a block has no `userName` set.

### Sorting: `jmri-cli block by<column>`

Every column is sortable via a `by<column>` sibling subcommand (same
convention as `roster by<column>` above): `block byid` (System ID),
`block byname` (Block, default), `block bystate` (State), `block bysensor`
(Sensor), `block bylength` (Length), `block bycurvature` (Curvature),
`block byspeed` (Speed), `block bycomment` (Comment).

## `jmri-cli block status <name>` / `block find <name>`

Show one block's full state, including its `value` field. `<name>` matches
either JMRI's system name (`"IB1"`) or its user-friendly `userName`
(`"Montagne A"`), case-insensitive, tolerant of an unambiguous fragment. No
side effects. `find` is an alias for `status`, kept for naming consistency
with every other domain's "resolve one, no side effects" command.

```bash
$ jmri-cli block find "montagne a"
name=Montagne A system_id=IB1 state=UNOCCUPIED sensor=RS24 value=None
```

## `jmri-cli block findr [by<column>] <regex>` / `block findg [by<column>] <glob>`

List every block whose name matches a pattern — a filtered `block
list`-style table, sorted by name by default unless a `by<column>` word
(same choices as `block by<column>` above) is given right before the
pattern. Zero matches is not an error, just `No blocks match '<pattern>'`.
Same regex (`re.search`, case-insensitive) vs. glob (`fnmatch`,
case-insensitive) split as `roster findr`/`findg`.

```bash
$ jmri-cli block findr byid '^Montagne'
System ID ▼  Block       State       Sensor    Length    Curvature  Speed    Comment
-----------  ----------  ----------  --------  --------  -----------  -------  ---------
IB1          Montagne A  UNOCCUPIED  RS24        934.24            2  Fifty
IB2          Montagne B  OCCUPIED    RS42       1661.63            1  Sixty
```

## `jmri-cli signal` / `signal list`

Show the current aspect of every signal mast known to JMRI. Covers
`signalMast` objects only, not `signalHead` — see
[architecture.md](architecture.md#signal-masts-list_signals--get_signal--set_signal-26)
for why. No side effects. Bare `jmri-cli signal` is identical to
`jmri-cli signal list`.

```bash
$ jmri-cli signal
System ID                    Signal ▼    Aspect    Comment    DCC system
---------------------------  ----------  --------  ---------  ------------
ZF$dsm:DB-HV-1969:block(31)  bloc31      Unknown              DCC++ Zou
```

Aspect names (`Hp0`, `Hp1`, `Hp2`, `Unknown`, ...) are whatever vocabulary
the mast's configured signal system uses (e.g. German `DB-HV-1969`) —
passed through verbatim, never hardcoded or translated by this project.
`Comment` shows any free text set on the mast in PanelPro's own editor —
blank when unset, as above. `DCC system` shows which DCC connection owns
the mast, resolved from its system name's leading prefix character (`Z`
above) — `-` for a JMRI-internal mast with no power connection, same rule
as `turnout`/`light`.

### `--with-aspects`: add a "Valid aspects" column

`jmri-cli signal list --with-aspects` (also works on bare `jmri-cli signal
--with-aspects`) adds one extra column listing each mast's full valid-aspect
vocabulary — the same list `signal aspects <name>` prints, fetched live and
concurrently for every mast (one extra HTTP request per mast, so this is
slower than the plain table; omit the flag for the fast default). A mast
whose aspects can't be derived (see `signal aspects` below) shows `?` in
this column instead of failing the whole command.

```bash
$ jmri-cli signal list --with-aspects
System ID                     Signal ▼   Aspect  Comment          DCC system    Valid aspects
-----------------------------------------------------------------------------------------------
TF$dsm:DB-HV-1969:block(103)  LostDemoSignal  Hp0  Just a demo...  taya (accessories)  Hp0, Hp1
```

### Sorting: `jmri-cli signal by<column>`

Every column is sortable via a `by<column>` sibling subcommand (same
convention as `roster by<column>` above): `signal byid` (System ID),
`signal byname` (Signal, default), `signal byaspect` (Aspect),
`signal bycomment` (Comment), `signal bydccsystem` (DCC system).

## `jmri-cli signal status <name>` / `signal find <name>`

Show one signal mast's full state. `<name>` matches either JMRI's system
name (e.g. `"ZF$dsm:DB-HV-1969:block(31)"`) or its user-friendly
`userName`, case-insensitive, tolerant of an unambiguous fragment of
`userName` — but **not** a fragment of the system name. JMRI
auto-generates long system names for DCC-driven masts and, unlike most
turnouts, these are commonly left without a `userName` set in PanelPro; if
so, only the exact full system name resolves. Set a `userName` per mast in
PanelPro if you want short-fragment matching to work. No side effects.
`find` is an alias for `status`, kept for naming consistency with every
other domain's "resolve one, no side effects" command.

```bash
$ jmri-cli signal find "ZF\$dsm:DB-HV-1969:block(31)"
name=Entry Signal A system_id=ZF$dsm:DB-HV-1969:block(31) aspect=Hp1 comment=- dcc_system=DCC++ Zou
```

## `jmri-cli signal findr [by<column>] <regex>` / `signal findg [by<column>] <glob>`

List every signal mast whose name matches a pattern — a filtered `signal
list`-style table, sorted by name by default unless a `by<column>` word
(same choices as `signal by<column>` above) is given right before the
pattern. Zero matches is not an error, just `No signal masts match
'<pattern>'`. Same regex (`re.search`, case-insensitive) vs. glob
(`fnmatch`, case-insensitive) split as `roster findr`/`findg`.

```bash
$ jmri-cli signal findr '^bloc'
System ID                    Signal ▼    Aspect    Comment    DCC system
---------------------------  ----------  --------  ---------  ------------
ZF$dsm:DB-HV-1969:block(31)  bloc31      Unknown              DCC++ Zou

$ jmri-cli signal findg byid 'bloc*'
System ID ▼                  Signal    Aspect    Comment    DCC system
---------------------------  --------  --------  ---------  ------------
ZF$dsm:DB-HV-1969:block(31)  bloc31    Unknown              DCC++ Zou
```

## `jmri-cli signal set <name> <aspect>`

Set a signal mast's aspect. **This writes to JMRI and, on a mast driven by
external hardware (e.g. a DCC accessory decoder or a custom
microcontroller), changes what the physical signal displays on the real
layout.** Resolves `<name>` the same tolerant way as `signal status`.
`<aspect>` is **not validated locally** — JMRI's JSON API does not expose
the list of valid aspects for a given mast (that vocabulary lives in the
mast's signal system definition inside JMRI, not over `/json/*`) — but
JMRI does validate it server-side, and an unknown aspect name comes back
as a hard error rather than a silent non-confirm.

```bash
$ jmri-cli signal set "ZF\$dsm:DB-HV-1969:block(31)" Hp0
name=Entry Signal A system_id=ZF$dsm:DB-HV-1969:block(31) aspect=Hp0 comment=- dcc_system=DCC++ Zou
```

The aspect is re-read after the command and confirmed the same honest way
as `power on`/`off`/`turnout close`/`throw` — if a *valid* aspect still
doesn't match after the command (e.g. unresponsive external hardware), the
command prints a warning to stderr and exits with code 1. **Fixed**: the
first live test of this command showed the POST completing with no HTTP
error but the aspect never actually changing — root-caused to this project
sending the wrong JSON field (`"aspect"` instead of the `"state"` key
JMRI's server actually reads), not a hardware issue. See
[architecture.md](architecture.md#signal-masts-list_signals--get_signal--set_signal-26)
for the full diagnosis.

## `jmri-cli signal aspects <name>`

Print the valid aspect names for one signal mast, one per line — resolves
`<name>` the same tolerant way as `signal status`. No side effects.

JMRI's JSON API never exposes a mast's valid-aspect vocabulary (see
[architecture.md](architecture.md#signal-masts-list_signals--get_signal--set_signal-26)
for how this is derived instead: JMRI's web server statically serves its own
`xml/signals/<system>/appearance-<type>.xml`, parsed from the mast's own
JMRI system name). This is also what feeds `signal set`'s aspect
Tab-completion in the interactive shell — see
[Shell tab-completion](#shell-tab-completion-inside-the-interactive-shell) above.

Does **not** include `unlit`/`off` — whether a mast can be unlit is a
separate per-mast "This Mast can be unlit" checkbox in PanelPro, not part of
the signal system's aspect vocabulary and not derivable from JMRI's API (see
`signal off` below).

```bash
$ jmri-cli signal aspects LostDemoSignal
Hp0
Hp1
```

## `jmri-cli signal off <name>`

Darken a signal mast — shortcut for `jmri-cli signal set <name> off`.
Resolves `<name>` the same tolerant way as `signal status`. **Writes to
JMRI** (real hardware if DCC-driven), same re-read/confirm contract as
`signal set`.

Whether this is meaningful for a given mast depends on that mast's own
"This Mast can be unlit" setting in PanelPro — JMRI accepts the `lit` flag
on **any** mast regardless of that setting (confirmed live), so a confirmed
exit code 0 here does not by itself guarantee the mast was configured to be
unlit-capable.

```bash
$ jmri-cli signal off LostDemoSignal
name=LostDemoSignal system_id=TF$dsm:DB-HV-1969:block(103) aspect=OFF comment=Just a demo signal in the middle of the layout dcc_system=taya (accessories) address=103
```

## No CLI for executor mode

The MCP-only `set_executor_mode`/`get_executor_mode` tools (concise,
no-narration response style — see [architecture.md](architecture.md))
have no `jmri-cli` equivalent, unlike every other tool in this project.
They hold no JMRI state and make no JMRI calls at all — the whole point of
the flag is that it persists across tool calls within one long-lived MCP
session, which a fresh, one-shot `jmri-cli` invocation never has, so there
would be nothing for a CLI command to meaningfully exercise.

## Exit codes

All subcommands return 0 on success, 1 on error (JMRI unreachable, unknown
name, ambiguous name, or an unconfirmed write command). `throttle speed`/
`forward`/`reverse`/`stop` return 2 for a CLI usage error specific to
throttle commands — a missing mandatory `--hold` outside the shell, or a
missing locomotive argument to `stop` inside the shell. Errors go to
stderr; normal output goes to stdout.

## Development conventions for `jmri_cli/*.py`

These rules came out of the constants-extraction/i18n refactor and apply to
every new `jmri_cli/*.py` command, not just the ones touched by that refactor.
See [architecture.md](architecture.md) for the underlying design
(`constants/`, `jmri_errors.py`, `i18n/`); this section is the checklist to
follow when writing or reviewing CLI code day to day.

**No hardcoded literals.**
- Magic strings/numbers (state codes, id prefixes, ranges, the sort
  indicator, ...) belong in a `constants/` module (`jmri_core`'s
  `constants/cli.py` for CLI-facing ones), never inline in `jmri_cli/*.py`.
  If you need a new one, check `constants/cli.py` first — it's probably
  already there.
- Every user-facing message goes through the hand-rolled i18n system
  (`packages/jmri-core/src/jmri_core/i18n/`), never a raw f-string. This is a
  project-specific choice (explicitly not gettext or an external i18n
  library) — do not introduce one.
- The **only** exception is `key=value` diagnostic output (e.g.
  `f"address={address} speed={speed}"`): those labels stay English
  unconditionally, treated as machine/script-parseable logging output, not
  translated prose. Don't wrap them in `i18n.t()`.

**Errors: raise structured, translate at the boundary.**
- `jmri_client`/`jmri_ws` never bake English into an exception. They raise
  `JmriError(code, **kwargs)` (the one shared class — do not reintroduce a
  second `JmriError`/aliased import; `except JmriError` must catch both
  HTTP- and WS-origin errors uniformly).
- `jmri_cli/*.py` catch sites translate at the point they print:
  `print(i18n.error(exc), file=sys.stderr)`. If a catch site needs to
  prepend domain-specific context (an address, a function number) instead
  of the generic "Error: {message}" shape, add a dedicated `cli.*` key
  taking a `message=` kwarg and call `i18n.t(key, message=str(exc), ...)`
  directly — don't hand-format the prefix.
- `tools/*.py` catch sites return `{"error": i18n.t(f"errors.{exc.code}",
  **exc.kwargs)}` — no prefix template, since the dict's `"error"` key
  already carries that meaning to the LLM host.

**Tables and argparse help: translate at call time, not import time.**
- Every file with a `tabulate()` call gets a small `_headers()` (or
  `_<domain>_headers()`) helper building `[i18n.t("headers.x"), ...]` and
  called fresh at each print site — never a module-level list. `i18n`
  reads `JMRI_MCP_LANG` dynamically, so headers must be resolved when the
  command actually runs, not when the module was first imported.
- The `▼` sort indicator is never part of a translated string. Use the
  shared `SORT_INDICATOR` constant, appended after the fact:
  `headers[column] += SORT_INDICATOR` or `system_id += SORT_INDICATOR`
  inside the `_headers()` helper — not baked into an `en.json`/`fr.json`
  literal, not string-concatenated ad hoc at the call site.
- `jmri_cli/parser.py`'s `build_parser()` runs fresh per invocation (after
  `JMRI_MCP_LANG` is already set), so every `help=` string is
  `i18n.t("help.<group>.<leaf>")` or `i18n.t("help.arg.<name>")` for a
  positional/optional argument. Check `i18n/en.json`'s `help.*` namespace
  for an existing key with matching English text before adding a new one
  — most argument-help strings are shared across groups (`help.arg.*`).
- Front-page / group command-list rendering (`jmri_cli/__init__.py`,
  `jmri_cli/shell.py`) builds its name → help-text mapping from
  `i18n.t(f"help.group.{name}")`, not a hardcoded dict.

**Adding a new i18n string.** Add the key to **both** `i18n/en.json` and
`i18n/fr.json` in the same change — a key present in only one language
silently falls back to English at runtime (`i18n.lookup()` never raises),
which hides missing translations instead of surfacing them at review time.

**Small helper functions still need docstrings.** `_row()`/`_label()`/
`_headers()`-style one-liners are easy to skip, but every function in
`jmri_cli/*.py` gets at least a one-line docstring — consistent with every
`async def <group>_<leaf>` command function, which already documents
`Args`/`Returns`. A helper with an obvious name still benefits from a
docstring stating what shape it returns or what it's used for (e.g. "the
name find_regex/find_glob match against").

**Testing.** Tests must not hardcode an English literal that duplicates
production text sourced from `en.json` — assert against
`jmri_core.i18n.lookup("en", key, **kwargs)` (or the `expect_error()`
helper in `jmri_core.testing.plugin` for `JmriError` codes) instead of a
re-typed string, so a wording change in `en.json` doesn't silently desync
the test suite. The autouse `JMRI_MCP_LANG=en` fixture in that same plugin
keeps the suite deterministic regardless of the developer's shell
environment — don't remove it, and don't add a test that depends on
French output without explicitly setting the env var for that test.
