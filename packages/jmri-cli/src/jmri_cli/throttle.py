"""Throttle commands: `jmri-cli throttle [acquire|release|speed|stop|estop|direction|on|off|function|sniff]`.

Talks to jmri_ws.py. Two connection modes now coexist:
  - One-shot (the default: `client=None`): a fresh WebSocket connection is
    opened for the one command, then closed — see module docstring in
    jmri_cli for why this differs from the MCP server's single
    long-lived connection. Because that connection closes right after
    acting, JMRI itself has nothing left to query between two `jmri-cli
    throttle` invocations — state.py's local cache is what `throttle`
    (bare) and `speed <loco>` (no value) read back.
  - Shared (`client=<JmriWsClient>`, passed by cli/shell.py): the caller
    owns a long-lived connection across many commands, so a nonzero speed
    genuinely keeps the locomotive moving instead of being released the
    instant one command's connection closes — see `_client_scope()`.

Every WS-based command function below accepts an optional `client` keyword
for this reason. `speed`/`stop`/`forward`/`reverse` additionally support
ramping (`--rampup`/`--rampdown`) and, in one-shot mode only, a mandatory
`--hold` whenever the resulting speed is nonzero — seeing this
project's history of a "hold the connection open a fixed number of
seconds" hack not being a real fix (a throttle held open for exactly N
seconds just stops the locomotive at second N, not on command), one-shot
mode never holds a nonzero speed indefinitely; only the shell does.

Naming convention used throughout this module: `speed_percent` is the
CLI-facing value (a float that MAY be negative, as shorthand for
"reverse at this magnitude" — see throttle_speed), and is NEVER passed
directly to JmriWsClient. Only a resolved `*_fraction` value (always
0.0-1.0, or literally -1.0 inside throttle_estop only) ever reaches
`client.set_speed()`. This keeps the CLI-only negative-percent shorthand
strictly separate from JMRI's real wire-level emergency-stop sentinel.
"""

import argparse
import asyncio
import contextlib
import datetime
import json
import sys

from jmri_core import i18n
from jmri_core.constants.cli import (
    IDLE_POLL_SECONDS,
    MAX_FUNCTION_NUMBER,
    MAX_SPEED_PERCENT,
    MIN_FUNCTION_NUMBER,
    MIN_SPEED_PERCENT,
    SNIFF_THROTTLE_ID_PREFIX,
)
from jmri_core.constants.client_tuning import (
    RELEASE_FUNCTION_SETTLE_DELAY_SECONDS,
    STOP_LOCOMOTIVE_RAMPDOWN_SECONDS_AT_FULL_SPEED,
)
from jmri_core.constants.lighting import is_light_label
from jmri_core.constants.protocol import FIELD_FORWARD
from jmri_core.jmri_client import (
    JmriError,
    default_system_prefix,
    get_roster,
    get_roster_function_labels,
    get_systems,
    resolve_dcc_prefix,
    resolve_max_speed_percent,
    resolve_roster_entry,
    resolve_system_name,
)
from jmri_core.jmri_ws import JmriWsClient
from jmri_core.jmri_ws.ramp import execute_speed_change as _execute_speed_change
from tabulate import tabulate

from jmri_cli import state as _state
from jmri_cli._common import cli_throttle_id, run_hold_in_background, wait_for_holds
from jmri_cli._match import find_glob, find_regex


async def _resolve_address(loco: str) -> int:
    """Resolve a CLI-typed locomotive reference to a DCC address.

    Accepts a bare DCC address ("3"), a roster name, or an unambiguous
    fragment of one ("autorail"). A numeric value not found in the roster
    is still accepted as a raw address — this project has no server-side
    scan of what's actually on the DCC bus (verified live, see
    CLAUDE.md), so hardware never added to JMRI's roster must stay
    reachable by address alone.
    """
    stripped = loco.strip()
    try:
        roster = await get_roster()
        entry = resolve_roster_entry(stripped, roster)
        return entry["address"]
    except JmriError:
        if stripped.lstrip("-").isdigit():
            return int(stripped)
        raise


async def _resolve_prefix(address: int, explicit_prefix: str | None = None) -> str | None:
    """Return `explicit_prefix` unchanged if given, else auto-detect from the roster's DccSystem.

    Issue #60: without this, every acquire_throttle call in this module
    would silently target JMRI's default command station regardless of
    which one the locomotive is actually wired to — on a multi-station
    layout, a loco on a secondary station (e.g. Taya) would accept speed
    commands that "succeed" but are inaudible to its real decoder, since
    JMRI has no way to reject a command sent to the wrong station. Falls
    back to None (JMRI's default) if the address has no roster entry, no
    DccSystem attribute set, or the roster lookup itself fails — never
    raises, so a failed auto-detection never blocks the acquire.
    """
    if explicit_prefix is not None:
        return explicit_prefix
    try:
        return await resolve_dcc_prefix(address)
    except JmriError:
        return None


def _direction_name(forward: bool) -> str:
    """Readable "forward"/"reverse" for JMRI's raw boolean direction field."""
    return "forward" if forward else "reverse"


async def _system_suffix(prefix: str | None) -> str:
    """ " system=<name>" when `prefix` differs from JMRI's default command
    station, else "" — the shared "only mention it when it's unusual" rule
    for acquire/speed/etc. messages (a single-station layout, the common
    case, should never see this noise). Never raises: a failed default-
    system lookup silently omits the suffix rather than failing the
    command it's decorating.
    """
    try:
        default_prefix = await default_system_prefix()
    except JmriError:
        return ""
    if prefix is None or prefix == default_prefix:
        return ""
    name = await resolve_system_name(prefix)
    return f" system={name or prefix}"


def _throttle_headers() -> list[str]:
    """Build translated table headers for `tabulate()`, resolved at call time (not import time) so they reflect the active JMRI_MCP_LANG."""
    return [
        i18n.t("headers.address"),
        i18n.t("headers.name"),
        i18n.t("headers.speed"),
        i18n.t("headers.direction"),
        i18n.t("headers.functions_on"),
        i18n.t("headers.dcc_system"),
    ]


@contextlib.asynccontextmanager
async def _client_scope(client: JmriWsClient | None):
    """Yield `client` if given (shell mode — caller owns its lifecycle,
    never closed here), else construct and close a fresh one-shot client.

    Every WS-based throttle_* function routes its JMRI calls through this,
    so the same function body works identically whether called one-shot
    (client=None, from a plain `jmri-cli throttle ...` invocation) or from
    the interactive shell (client=<shared JmriWsClient>, see shell.py).
    """
    if client is not None:
        yield client
        return
    owned = JmriWsClient()
    try:
        yield owned
    finally:
        await owned.close()


def _background_hold(address: int, change) -> None:
    """Run a ramp/hold/auto-stop sequence for `address` in the background
    (shell mode with `--hold` only — see throttle_speed/_direction_one),
    updating state.py's cache with the real final state once it completes
    instead of the estimate printed immediately at dispatch time.

    Errors and cancellation (superseded by a newer command on the same
    address, or the shell exiting — see run_hold_in_background and
    shell.py's run_shell()) are swallowed here deliberately: nothing is
    left awaiting this task directly, so an unhandled exception would
    otherwise only surface via asyncio's default background-task
    exception logging instead of a clean CLI-style message.
    """

    async def _run() -> None:
        try:
            data = await change
        except asyncio.CancelledError:
            return
        except JmriError as exc:
            print(
                i18n.t("cli.throttle_error_address", address=address, message=str(exc)),
                file=sys.stderr,
            )
            return
        speed = data.get("speed")
        forward = data.get("forward")
        _state.update_address(
            address,
            **{
                **({"speed": speed} if speed is not None else {}),
                **({"forward": forward} if forward is not None else {}),
            },
        )

    run_hold_in_background(address, _run())


async def _roster_display_by_address() -> dict[int, dict[str, str]]:
    """Build an {address: {"name", "dcc_system"}} lookup from the live
    roster, for display only. "dcc_system" is already resolved to the
    system's full name (see _dcc_system_display-equivalent below) so
    throttle_list/find can print it directly.

    Returns an empty dict (never raises) if JMRI is unreachable — callers
    fall back to "-" for both columns rather than failing outright, since
    throttle_list/find read a local, offline-safe cache and a display-only
    roster lookup shouldn't take away that guarantee.
    """
    try:
        roster = await get_roster()
        systems = await get_systems()
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        print(i18n.t("cli.throttle_roster_names_unavailable"), file=sys.stderr)
        return {}
    names_by_prefix = {str(s.get("prefix", "")): s.get("name") for s in systems}
    default_prefix = next((s.get("prefix") for s in systems if s.get("default")), None)
    result = {}
    for entry in roster:
        dcc_system = entry.get("dcc_system") or default_prefix
        dcc_system_display = (names_by_prefix.get(dcc_system) or dcc_system) if dcc_system else "-"
        result[entry["address"]] = {"name": entry["name"], "dcc_system": dcc_system_display}
    return result


async def throttle_list(args: argparse.Namespace) -> int:
    """Print last-known speed/direction/functions for every locomotive this CLI has touched.

    Reads state.py's local cache, not a live JMRI query — see this
    module's docstring for why a fresh CLI connection has nothing live to
    ask between invocations. Empty until at least one `throttle speed`/
    `direction`/`on`/`off`/etc has been run. The Name column is the one
    exception: it's resolved from a live roster lookup so it stays
    accurate even for a loco this CLI hasn't touched — falls back to "-"
    per address (not a command failure) if JMRI is unreachable or the
    address has no roster entry.

    Args:
        args: Parsed CLI arguments; no fields used.

    Returns:
        0 always (an empty cache, or JMRI being unreachable for the Name
        lookup, is not an error).
    """
    cache = _state.load_state()
    if not cache:
        print(i18n.t("cli.throttle_no_locos_touched"))
        return 0

    display = await _roster_display_by_address()
    rows = []
    for address, info in sorted(cache.items(), key=lambda kv: int(kv[0])):
        entry = display.get(int(address), {})
        rows.append(
            _cache_row(
                int(address),
                name=entry.get("name", "-"),
                dcc_system=entry.get("dcc_system", "-"),
                info=info,
            )
        )
    print(tabulate(rows, headers=_throttle_headers()))
    return 0


def _cache_row(
    address: int, *, name: str = "-", dcc_system: str = "-", info: dict | None = None
) -> list:
    """Build one throttle_list-style row for `address` from state.py's local cache.

    Args:
        address: DCC address to read cached throttle state for.
        name: Roster display name, or "-" if unknown/not looked up. Callers
            that already have a roster entry in scope (throttle_find,
            _throttle_find_pattern) pass it directly instead of triggering
            a second roster fetch here.
        dcc_system: The loco's DCC command station's full system name, or
            "-" if unknown/not set.
        info: Pre-fetched cache entry for `address`, or None to look it up
            (throttle_list already has the full cache loaded and passes
            each entry in directly rather than reloading it per address).
    """
    if info is None:
        info = _state.load_state().get(str(address), {})
    speed = info.get("speed")
    speed_display = "-" if speed is None else f"{speed * 100:.0f}%"
    direction = info.get("forward")
    direction_display = "-" if direction is None else _direction_name(direction)
    functions = info.get("functions", {})
    on_functions = sorted(int(n) for n, v in functions.items() if v)
    functions_display = ", ".join(f"F{n}" for n in on_functions) or "-"
    return [address, name, speed_display, direction_display, functions_display, dcc_system]


async def throttle_find(args: argparse.Namespace) -> int:
    """Resolve a locomotive name/fragment/address to its roster identity and last-known throttle state.

    Read-only — resolves via the roster (same tolerant matching as `roster
    find`/`_resolve_address`) but never opens a JMRI connection; the
    speed/direction/functions shown come from state.py's local cache (see
    `throttle_list`'s docstring for why a fresh connection has nothing live
    to ask between CLI invocations), so they read "-" for a locomotive this
    CLI hasn't touched yet even if it's actually moving under JMRI/another
    client's control.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, a fragment of
            it, or a DCC address).

    Returns:
        0 on success, 1 if JMRI is unreachable or `args.loco` is ambiguous
        or matches no roster entry (a bare numeric address always resolves,
        even if absent from the roster).
    """
    try:
        address = await _resolve_address(args.loco)
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1

    display = await _roster_display_by_address()
    entry = display.get(address, {})
    _, name, speed, direction, functions, dcc_system = _cache_row(
        address, name=entry.get("name", "-"), dcc_system=entry.get("dcc_system", "-")
    )
    print(
        f"address={address} name={name} speed={speed} direction={direction} "
        f"functions_on={functions} dcc_system={dcc_system}"
    )
    return 0


def _roster_label(entry: dict) -> str:
    """The name find_regex/find_glob match against: the roster entry's name."""
    return str(entry.get("name", ""))


async def _throttle_find_pattern(args: argparse.Namespace, *, regex: bool) -> int:
    """Shared body for throttle_findr/throttle_findg: list every roster entry matching a pattern.

    Filters the roster by name (same as roster_findr/findg) but shows each
    match's last-known throttle state (from state.py's local cache,
    `throttle_list`-style) instead of roster fields — the throttle-relevant
    view of a name search. Zero matches is not an error.
    """
    try:
        roster = await get_roster()
        systems = await get_systems()
        matcher = find_regex if regex else find_glob
        matches = matcher(args.pattern, roster, _roster_label)
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1

    if not matches:
        print(i18n.t("cli.no_roster_entries_match", pattern=args.pattern))
        return 0
    names_by_prefix = {str(s.get("prefix", "")): s.get("name") for s in systems}
    default_prefix = next((s.get("prefix") for s in systems if s.get("default")), None)
    rows = []
    for e in sorted(matches, key=lambda e: _roster_label(e).casefold()):
        dcc_system = e.get("dcc_system") or default_prefix
        dcc_system_display = (names_by_prefix.get(dcc_system) or dcc_system) if dcc_system else "-"
        rows.append(
            _cache_row(e["address"], name=_roster_label(e) or "-", dcc_system=dcc_system_display)
        )
    print(tabulate(rows, headers=_throttle_headers()))
    return 0


async def throttle_findr(args: argparse.Namespace) -> int:
    """List every roster entry whose name matches a regular expression (case-insensitive, re.search).

    Args:
        args: Parsed CLI arguments; uses `args.pattern` (a Python regex,
            matched against each roster entry's name).

    Returns:
        0 on success (including zero matches), 1 if JMRI is unreachable or
        `args.pattern` is not a valid regex.
    """
    return await _throttle_find_pattern(args, regex=True)


async def throttle_findg(args: argparse.Namespace) -> int:
    """List every roster entry whose name matches a shell-style glob (case-insensitive, *, ?, [...]).

    Args:
        args: Parsed CLI arguments; uses `args.pattern` (a glob, matched
            against each roster entry's name).

    Returns:
        0 on success (including zero matches), 1 if JMRI is unreachable.
    """
    return await _throttle_find_pattern(args, regex=False)


async def _acquire_one(address: int, prefix: str | None, *, client: JmriWsClient) -> bool:
    """Acquire one address. Returns True on success. Prints the same
    "system=<name>" suffix rule as the old single-loco throttle_acquire —
    see there for why.
    """
    try:
        resolved_prefix = await _resolve_prefix(address, prefix)
        data = await client.acquire_throttle(cli_throttle_id(address), address, resolved_prefix)
        system_suffix = await _system_suffix(resolved_prefix)
    except JmriError as exc:
        print(
            i18n.t("cli.throttle_error_address", address=address, message=str(exc)), file=sys.stderr
        )
        return False

    _state.update_address(address, speed=data.get("speed"), forward=data.get("forward"))
    print(
        f"address={address} speed={data.get('speed')} "
        f"forward={data.get('forward')} (acquired){system_suffix}"
    )
    return True


async def throttle_acquire(args: argparse.Namespace, *, client: JmriWsClient | None = None) -> int:
    """Acquire a loco by name/fragment/address, or every touched loco if none is given.

    Same "loco optional, defaults to every known locomotive" pattern as
    `engine-start`/`engine-stop`: with no `loco`, this falls back to
    state.py's local touched-address cache, whether called one-shot or
    from the shell.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every locomotive in state.py's local
            touched-address cache) and `args.prefix` (optional command
            station prefix, only meaningful with an explicit `loco`).
        client: Shared connection when called from the interactive shell;
            None (default) opens and closes a fresh one-shot connection.

    Returns:
        0 if every targeted loco was acquired (or none were touched, with
        no `args.loco` given), 1 if JMRI is unreachable or any acquire was
        rejected.

    Prints " system=<name>" per locomotive whenever its acquisition
    targeted a command station OTHER than JMRI's default one (an explicit
    `args.prefix`, or the roster's own DccSystem attribute — see
    _resolve_prefix), so it's obvious at a glance which station a
    multi-station layout actually used; omitted on the common
    single-station case.
    """
    if args.loco:
        try:
            addresses = [await _resolve_address(args.loco)]
        except JmriError as exc:
            print(i18n.error(exc), file=sys.stderr)
            return 1
    else:
        addresses = [int(a) for a in _state.load_state()]
        if not addresses:
            print(i18n.t("cli.throttle_no_locos_touched"))
            return 0

    ok = True
    try:
        async with _client_scope(client) as c:
            for address in addresses:
                if not await _acquire_one(address, args.prefix, client=c):
                    ok = False
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1
    return 0 if ok else 1


async def _release_one(address: int, *, client: JmriWsClient) -> bool:
    """Release one address this connection holds. Returns True on success
    (including the no-op "not held" case, which is not a failure).

    Immutable rule, verified directly against real JMRI (issue #59): releasing
    a throttle while ANY function (typically lights) is still active leaves
    the decoder in an unpredictable state, observed live as a flipped
    direction on the physical loco. So every labeled function for this loco
    is turned off first (via the same call throttle_off itself uses, which
    reports each one printed — "address=4 F0=off" etc. — so this is visible,
    not silent), and only then is any function the cache still shows as
    active (unlabeled ones, or if the labeled sweep above missed something)
    swept a second time, before release is ever sent. Then a short settle
    delay, since JMRI's ack only confirms the WS message was received, not
    that the DCC command has reached the decoder yet — releasing right
    after the ack raced the real command (issue #59, verified live).
    """
    throttle_id = cli_throttle_id(address)
    try:
        state = client.throttle_state(throttle_id)
        if state is None:
            print(f"address={address} not held by this connection, nothing to release")
            return True

        # Same call throttle_off itself uses (not a direct client.set_function
        # + cache-read shortcut): that path is proven to reliably reach real
        # JMRI and reports what it did, unlike relying on this cache alone,
        # which was found live to go stale after a genuinely successful
        # function-set (issue #59). bulk=True so a loco with no labeled
        # functions at all doesn't turn "nothing to turn off" into a release
        # failure.
        await _set_functions_one(
            address, None, state=False, lights_only=False, client=client, bulk=True
        )

        remaining = client.throttle_state(throttle_id) or {}
        active_functions = sorted(n for n, on in remaining.get("functions", {}).items() if on)
        for n in active_functions:
            await client.set_function(throttle_id, n, False)

        await asyncio.sleep(RELEASE_FUNCTION_SETTLE_DELAY_SECONDS)
        await client.release_throttle(throttle_id)
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return False

    print(f"address={address} released")
    return True


async def throttle_release(args: argparse.Namespace, *, client: JmriWsClient | None = None) -> int:
    """Release a loco's throttle by name/fragment/address, or every loco this
    connection holds if none is given, if this connection holds it.

    A throttle is only meaningfully released on the connection that holds
    it. A one-shot CLI invocation (client=None) opens a brand new
    connection that has never acquired anything, so there is nothing to
    release there — acquiring first just to release again would create a
    JMRI-side throttle object reset to its software defaults (forward=True
    among others, NOT the decoder's real current state — see CLAUDE.md's
    verified facts) and immediately drop it, silently flipping a moving
    real locomotive's direction for no reason (issue #59, reproduced live
    against 3 real locos). So a one-shot `throttle release` is a no-op
    print, not a wire round-trip, for every address involved. Inside the
    shell (client=<shared>), releases for real whatever the shell's own
    connection actually holds.

    Same "loco optional, defaults to every known locomotive" pattern as
    `engine-start`/`engine-stop`/`acquire` — but sourced from what this
    connection actually holds (`client.all_throttle_states()`), not
    state.py's local touched-address cache, since releasing something
    never acquired on this connection is meaningless.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every locomotive this connection holds).
        client: Shared connection when called from the interactive shell;
            None (default) means a one-shot invocation, which never holds
            any throttle to begin with.

    Returns:
        0 if every targeted loco was released (or nothing was held, with
        no `args.loco` given), 1 if JMRI is unreachable, `args.loco`
        doesn't resolve, or any release was rejected.
    """
    if args.loco:
        try:
            addresses = [await _resolve_address(args.loco)]
        except JmriError as exc:
            print(i18n.error(exc), file=sys.stderr)
            return 1
    else:
        if client is None:
            print(i18n.t("cli.throttle_no_locos_touched"))
            return 0
        addresses = sorted(
            {
                info["address"]
                for info in client.all_throttle_states().values()
                if info.get("address") is not None
            }
        )
        if not addresses:
            print(i18n.t("cli.throttle_no_locos_touched"))
            return 0

    if client is None:
        for address in addresses:
            print(f"address={address} not held by this connection, nothing to release")
        return 0

    ok = True
    for address in addresses:
        if not await _release_one(address, client=client):
            ok = False
    return 0 if ok else 1


async def throttle_speed(args: argparse.Namespace, *, client: JmriWsClient | None = None) -> int:
    """Get or set a loco's speed.

    With no `args.speed_percent`, this acquires the loco (which resyncs on
    JMRI's real current speed) and prints it without sending any speed
    command — a read, not a write. With a value, it sets speed as 0-100%
    of maximum; a NEGATIVE value is CLI-only shorthand for "flip direction
    and go at |value|%" (e.g. `-40` means: if currently forward, switch to
    reverse at 40%; if already reverse, switch to forward at 40% — a
    TOGGLE relative to the loco's current direction, not an absolute
    "always reverse"). A POSITIVE value never touches direction, whatever
    it currently is — this is what keeps `forward`/`reverse` meaningful as
    separate commands: a plain `speed 3 40` must never silently flip a
    loco that's currently in reverse. This sign handling is resolved
    entirely client-side (reading the acquired throttle's own current
    direction) and is unrelated to JMRI's own -1.0 emergency-stop
    sentinel, which only `throttle_estop` ever sends.

    `args.speed_percent` is always relative to THIS loco's own configured
    max, matching PanelPro's throttle slider convention: if the roster's
    "Throttle Speed Limit" (max_speed_percent, PanelPro's Roster Entry
    editor) is 20%, then `speed 40` moves it at 40% of that 20%, i.e. 8% of
    the raw decoder ceiling — never the raw ceiling itself. This mirrors
    PanelPro's own throttle window, which silently scales its slider by the
    same limit before sending to the decoder; JMRI's WebSocket "speed"
    field does NOT apply this scaling on its own, so it's done here,
    client-side, before ever reaching `client.set_speed()`. Most locos have
    no limit set (max_speed_percent defaults to 100), in which case this is
    a no-op. The printed speed is always un-scaled back to this same
    loco-relative percent, never the raw wire value.

    The printed line also appends " system=<name>" whenever the throttle
    was acquired on a command station OTHER than JMRI's default one (see
    _resolve_prefix/issue #60) — omitted entirely on the common
    single-station case to avoid cluttering every speed message.

    In one-shot mode (client=None), setting a nonzero speed WITHOUT
    `args.seconds` is a hard, upfront error — see module docstring for why
    a one-shot connection can never reliably hold a nonzero speed, no
    matter how long it delays before closing. Inside the shell,
    `args.seconds` is optional — omitting it holds the speed indefinitely
    (until another command or shell exit), same as today.

    Whenever `args.seconds` IS given, the loco holds that speed for that
    long, then always auto-stops (ramped via `args.rampdown` if given,
    else instantly) — a one-shot invocation must never exit leaving the
    layout moving with no connection left to control it, and inside the
    shell `--hold N` means "hold for N seconds, then stop", not "hold
    forever after N seconds" (bug found live: it used to only auto-stop in
    one-shot mode, silently leaving the loco moving forever after the hold
    when run inside the shell).

    In one-shot mode this ramp/hold/auto-stop sequence is awaited inline
    (the process must stay alive for it regardless). Inside the shell,
    though, `--hold N` runs as a BACKGROUND task instead of blocking the
    prompt: this function prints an immediate "started"-style
    acknowledgement (estimated final speed/direction plus the hold
    duration) and returns right away, while the actual ramp/hold/auto-stop
    continues under the shell's shared connection — see
    _common.run_hold_in_background. A second `speed`/`forward`/`reverse
    --hold` on the SAME address cancels/supersedes any hold already
    pending for it rather than letting both race. Any hold still pending
    when the shell exits is awaited to completion during shutdown (see
    shell.py's run_shell()), same guarantee the MCP server gives its own
    background ramps.

    Args:
        args: Parsed CLI arguments; uses `args.loco`, `args.speed_percent`
            (0-100, may be negative, or None to just read), `args.rampup`,
            `args.rampdown`, `args.seconds` (all seconds, optional).
        client: Shared connection when called from the interactive shell;
            None (default) opens and closes a fresh one-shot connection,
            and enforces the mandatory-`--hold` rule above.

    Returns:
        0 on success, 1 if JMRI is unreachable or the command is rejected,
        2 if `--hold` was required but not given (one-shot mode only).
    """
    one_shot = client is None

    if args.speed_percent is not None and one_shot:
        target_percent = abs(args.speed_percent)
        if target_percent > 0 and args.seconds is None:
            print(i18n.t("cli.throttle_hold_required"), file=sys.stderr)
            return 2

    try:
        address = await _resolve_address(args.loco)
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1

    throttle_id = cli_throttle_id(address)
    try:
        prefix = await _resolve_prefix(address)
        system_suffix = await _system_suffix(prefix)
        try:
            max_speed_percent = await resolve_max_speed_percent(address)
        except JmriError:
            max_speed_percent = 100
        scale = max(1, min(100, max_speed_percent)) / 100.0
        async with _client_scope(client) as c:
            acquired = await c.acquire_throttle(throttle_id, address, prefix)
            if args.speed_percent is None:
                data = acquired
            else:
                if args.speed_percent < 0:
                    info = c.throttle_state(throttle_id) or {}
                    target_forward = not info.get(FIELD_FORWARD, True)
                else:
                    target_forward = None
                target_fraction = (
                    max(MIN_SPEED_PERCENT, min(MAX_SPEED_PERCENT, abs(args.speed_percent))) / 100.0
                )
                scaled_target_fraction = target_fraction * scale

                if not one_shot and args.seconds is not None:
                    _background_hold(
                        address,
                        _execute_speed_change(
                            c,
                            throttle_id,
                            target_forward=target_forward,
                            target_fraction=scaled_target_fraction,
                            rampup=args.rampup,
                            rampdown=args.rampdown,
                            hold_seconds=args.seconds,
                        ),
                    )
                    forward = (
                        target_forward if target_forward is not None else acquired.get("forward")
                    )
                    _state.update_address(
                        address,
                        speed=scaled_target_fraction,
                        **({"forward": forward} if forward is not None else {}),
                    )
                    direction_suffix = (
                        f" direction={_direction_name(forward)}" if forward is not None else ""
                    )
                    hold_suffix = i18n.t("cli.throttle_hold_started_suffix", seconds=args.seconds)
                    print(
                        f"address={address} speed={target_fraction * 100:.0f}%{direction_suffix}{hold_suffix}{system_suffix}"
                    )
                    return 0

                data = await _execute_speed_change(
                    c,
                    throttle_id,
                    target_forward=target_forward,
                    target_fraction=scaled_target_fraction,
                    rampup=args.rampup,
                    rampdown=args.rampdown,
                    hold_seconds=args.seconds,
                )
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1

    speed = data.get("speed", acquired.get("speed"))
    forward = data.get("forward")
    _state.update_address(
        address, speed=speed, **({"forward": forward} if forward is not None else {})
    )
    direction_suffix = f" direction={_direction_name(forward)}" if forward is not None else ""
    print(
        f"address={address} speed={(speed or 0) / scale * 100:.0f}%{direction_suffix}{system_suffix}"
    )
    return 0


async def throttle_wait(args: argparse.Namespace, *, client: JmriWsClient | None = None) -> int:
    """Block until pending `--hold` background sequences finish.

    Only meaningful inside the shell (a one-shot invocation can't have any
    background hold pending — see is_ws_func). With `args.loco` given,
    waits only for that address's hold, if any is pending; with none,
    waits for every hold currently pending on this shell's connection.

    This is the only supported way to sequence a `--hold` and a following
    command in a `;`-chained batch (e.g. `speed 4 20 --hold 5; wait 4;
    release 4`) — `;` is purely a line-separator (see shell.py), so
    without an explicit `wait` step a following command runs immediately,
    racing the hold instead of waiting for it.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every currently pending hold).
        client: Shared connection when called from the interactive shell.

    Returns:
        0 always (nothing pending is not an error).
    """
    if args.loco:
        try:
            addresses = [await _resolve_address(args.loco)]
        except JmriError as exc:
            print(i18n.error(exc), file=sys.stderr)
            return 1
    else:
        addresses = None
    await wait_for_holds(addresses)
    return 0


async def throttle_stop(args: argparse.Namespace, *, client: JmriWsClient | None = None) -> int:
    """Controlled stop (speed 0) of one loco, or every touched loco if none is given.

    With no `args.loco`, this stops every locomotive state.py's local
    cache knows about — the same touched-address population bare
    `throttle` prints and `engine-start`/`engine-stop`/`on`/`off`/
    `forward`/`reverse` fall back to — regardless of whether called
    one-shot or from the shell. Locomotives never touched by this CLI (or only driven from
    a JMRI panel/other client) are out of reach here, same limitation any
    cache-driven CLI command has; use `power off` to cut power to the
    whole layout regardless of who's driving.

    `stop`'s target is always 0, so unlike `speed`/`forward`/`reverse` it
    has no `--hold`/`--rampup` flags at all — only `--rampdown`.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every cached address) and
            `args.rampdown` (seconds, optional).
        client: Shared connection when called from the interactive shell;
            None (default) opens and closes a fresh one-shot connection.

    Returns:
        0 if every targeted loco confirmed stopped, 1 if JMRI is
        unreachable or any command was rejected.
    """
    if args.loco:
        try:
            addresses = [await _resolve_address(args.loco)]
        except JmriError as exc:
            print(i18n.error(exc), file=sys.stderr)
            return 1
    else:
        addresses = [int(a) for a in _state.load_state()]
        if not addresses:
            print(i18n.t("cli.throttle_no_locos_to_stop"), file=sys.stderr)
            return 0

    ok = True
    try:
        async with _client_scope(client) as c:
            for address in addresses:
                throttle_id = cli_throttle_id(address)
                try:
                    prefix = await _resolve_prefix(address)
                    await c.acquire_throttle(throttle_id, address, prefix)
                    data = await _execute_speed_change(
                        c,
                        throttle_id,
                        target_forward=None,
                        target_fraction=0.0,
                        rampup=None,
                        rampdown=args.rampdown,
                        hold_seconds=None,
                    )
                    speed = data.get("speed", 0.0)
                    _state.update_address(address, speed=speed)
                    print(f"address={address} stopped")
                except JmriError as exc:
                    print(
                        i18n.t("cli.throttle_error_address", address=address, message=str(exc)),
                        file=sys.stderr,
                    )
                    ok = False
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1
    return 0 if ok else 1


async def throttle_estop(args: argparse.Namespace, *, client: JmriWsClient | None = None) -> int:
    """Emergency stop (JMRI decoder e-stop, speed -1.0) of one loco, or
    every touched loco if none is given. No ramp support — an emergency
    stop is a distinct decoder command that must be immediate, not gradual
    (see module docstring: JMRI's real -1.0 sentinel, never to be confused
    with `throttle_speed`'s CLI-only negative-percent shorthand).

    With no `args.loco`, this e-stops every locomotive state.py's local
    cache knows about — same "loco optional, defaults to state.py's
    touched-address cache" pattern as `on`/`off`/`stop`/`forward`/
    `reverse`/`engine-start`/`engine-stop`, not mandatory in the shell
    either. One address failing doesn't abort the rest.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every cached address).
        client: Shared connection when called from the interactive shell;
            None (default) opens and closes a fresh one-shot connection.

    Returns:
        0 if every targeted loco confirmed emergency-stopped, 1 if JMRI is
        unreachable or any command was rejected.
    """
    if args.loco:
        try:
            addresses = [await _resolve_address(args.loco)]
        except JmriError as exc:
            print(i18n.error(exc), file=sys.stderr)
            return 1
    else:
        addresses = [int(a) for a in _state.load_state()]
        if not addresses:
            print(i18n.t("cli.throttle_no_locos_to_stop"), file=sys.stderr)
            return 0

    ok = True
    try:
        async with _client_scope(client) as c:
            for address in addresses:
                try:
                    prefix = await _resolve_prefix(address)
                    await c.acquire_throttle(cli_throttle_id(address), address, prefix)
                    await c.set_speed(cli_throttle_id(address), -1.0)
                    _state.update_address(address, speed=-1.0)
                    print(f"address={address} emergency-stopped")
                except JmriError as exc:
                    print(
                        i18n.t("cli.throttle_error_address", address=address, message=str(exc)),
                        file=sys.stderr,
                    )
                    ok = False
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1
    return 0 if ok else 1


async def _direction_one(
    address: int, args: argparse.Namespace, *, forward: bool, one_shot: bool, client: JmriWsClient
) -> int:
    """Set direction for one address. Returns 0 on success, 1 on JMRI error, 2 if --hold was required but missing.

    Same shell-mode `--hold` backgrounding as throttle_speed (see its
    docstring) when a hold is requested and this isn't one-shot mode: an
    immediate "started"-style line is printed with the estimated final
    state instead of blocking the shell prompt for the hold's duration.
    """
    throttle_id = cli_throttle_id(address)
    try:
        prefix = await _resolve_prefix(address)
        acquired = await client.acquire_throttle(throttle_id, address, prefix)
        current_fraction = acquired.get("speed") or 0.0

        if one_shot and current_fraction > 0.0 and args.seconds is None:
            print(i18n.t("cli.throttle_hold_required_address", address=address), file=sys.stderr)
            return 2

        if not one_shot and args.seconds is not None:
            _background_hold(
                address,
                _execute_speed_change(
                    client,
                    throttle_id,
                    target_forward=forward,
                    target_fraction=current_fraction,
                    rampup=args.rampup,
                    rampdown=args.rampdown,
                    hold_seconds=args.seconds,
                ),
            )
            _state.update_address(address, forward=forward, speed=current_fraction)
            hold_suffix = i18n.t("cli.throttle_hold_started_suffix", seconds=args.seconds)
            print(f"address={address} direction={_direction_name(forward)}{hold_suffix}")
            return 0

        data = await _execute_speed_change(
            client,
            throttle_id,
            target_forward=forward,
            target_fraction=current_fraction,
            rampup=args.rampup,
            rampdown=args.rampdown,
            hold_seconds=args.seconds,
        )
    except JmriError as exc:
        print(
            i18n.t("cli.throttle_error_address", address=address, message=str(exc)), file=sys.stderr
        )
        return 1

    reported = data.get("forward", forward)
    speed = data.get("speed")
    _state.update_address(
        address, forward=reported, **({"speed": speed} if speed is not None else {})
    )
    print(f"address={address} direction={_direction_name(reported)}")
    return 0


async def throttle_direction(
    args: argparse.Namespace, *, forward: bool, client: JmriWsClient | None = None
) -> int:
    """Set direction for one loco, or every touched loco if none is given, ramping speed down/back-up around the flip if moving.

    If a loco is currently moving and this changes its direction, it
    first ramps down to 0 (using `args.rampdown` if given, else instant),
    flips direction, then ramps back up to the speed magnitude it had
    before the flip (using `args.rampup` if given, else instant). If a
    loco is stationary, or already facing the requested direction, this is
    just a plain (possibly no-op) direction set — `args.rampup`/
    `args.rampdown`/`args.seconds` are accepted but have nothing to act on.

    In one-shot mode, this needs one JMRI read per address (the acquire,
    to learn the current speed) before it can know whether the
    mandatory-`--hold` rule even applies — unlike `throttle_speed`/
    `throttle_stop`, which know the target speed from `args` alone and
    can reject before contacting JMRI at all. This is an accepted,
    documented exception, not an inconsistency to "fix" later.

    With no `args.loco`, this falls back to state.py's local
    touched-address cache and applies the direction change to every one
    of them — same "loco optional, defaults to every known locomotive"
    pattern as `engine-start`/`engine-stop`/`stop`/`on`/`off`, not
    mandatory in the shell either. A per-address `--hold`-required
    rejection (one-shot mode, that address moving) does not abort the
    rest of the loop.

    In the shell, `--hold` backgrounds each address's ramp/hold/auto-stop
    independently (see _direction_one and throttle_speed's docstring for
    the full backgrounding design) — with multiple addresses, this
    function returns as soon as every one of them has been dispatched,
    not when their holds finish.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every locomotive in state.py's local
            touched-address cache), `args.rampup`, `args.rampdown`,
            `args.seconds` (all seconds, optional).
        forward: True for `throttle forward`, False for `throttle reverse`
            — bound via functools.partial in parser.py so "forward" and
            "reverse" are each their own leaf subcommand, not a shared one
            with a choice argument.
        client: Shared connection when called from the interactive shell;
            None (default) opens and closes a fresh one-shot connection,
            and enforces the mandatory-`--hold` rule above.

    Returns:
        0 if every targeted loco's direction was set (or none were
        touched, with no `args.loco` given), 1 if JMRI is unreachable or
        any command was rejected, 2 if `--hold` was required for any
        moving loco but not given (one-shot mode only) and nothing else failed worse.
    """
    one_shot = client is None

    if args.loco:
        try:
            addresses = [await _resolve_address(args.loco)]
        except JmriError as exc:
            print(i18n.error(exc), file=sys.stderr)
            return 1
    else:
        addresses = [int(a) for a in _state.load_state()]
        if not addresses:
            print(i18n.t("cli.throttle_no_locos_touched"))
            return 0

    worst = 0
    try:
        async with _client_scope(client) as c:
            for address in addresses:
                code = await _direction_one(
                    address, args, forward=forward, one_shot=one_shot, client=c
                )
                worst = max(worst, code)
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1
    return worst


async def _resolve_function_numbers(
    address: int, function: str | None, *, lights_only: bool = False
) -> list[int]:
    """Resolve a CLI-typed function reference to one or more function numbers.

    `function` may be a bare number ("1"), an "F"-prefixed number ("F1",
    case-insensitive — the same form TAB-completion offers and `on`/`off`'s
    own status output prints, so typing back exactly what was just shown
    must work), a label fragment matched against this loco's roster-set
    function labels ("phares"), or None (every labeled function for this
    loco). Raises JmriError if a label/None lookup finds nothing — see
    throttle_on/throttle_off for why this deliberately does NOT fall back
    to F0 in that case.

    `lights_only`, when True, restricts a None/label-fragment lookup to
    functions whose label matches a light keyword (see
    jmri_core.constants.lighting.is_light_label) — the CLI equivalent of
    the MCP server's set_loco_lights tool. Ignored for a bare function
    number, which is always explicit regardless of its label.
    """
    stripped = function.strip() if function is not None else None
    numeric = stripped
    if numeric is not None and numeric[:1].casefold() == "f":
        numeric = numeric[1:]
    if numeric is not None and numeric.lstrip("-").isdigit():
        n = int(numeric)
        if not (MIN_FUNCTION_NUMBER <= n <= MAX_FUNCTION_NUMBER):
            raise JmriError(
                "invalid_function_number_range",
                min=MIN_FUNCTION_NUMBER,
                max=MAX_FUNCTION_NUMBER,
                n=n,
            )
        return [n]

    roster = await get_roster()
    entry = resolve_roster_entry(str(address), roster)
    labels = await get_roster_function_labels(entry["name"])
    if lights_only:
        labels = {n: label for n, label in labels.items() if is_light_label(label)}
    if not labels:
        if lights_only:
            raise JmriError("no_light_labeled_functions", name=entry["name"])
        raise JmriError("no_labeled_functions", name=entry["name"], address=address)

    if function is None:
        return sorted(labels)

    q = function.strip().casefold()
    matches = [n for n, label in labels.items() if q in label.casefold()]
    if not matches:
        available = ", ".join(f"F{n}={label}" for n, label in sorted(labels.items()))
        raise JmriError("no_labeled_function_match", query=function, available=available)
    return sorted(matches)


async def _set_functions_one(
    address: int,
    function: str | None,
    *,
    state: bool,
    lights_only: bool,
    client: JmriWsClient,
    bulk: bool = False,
) -> bool:
    """Resolve and set one or more functions for one address. Returns True on full success.

    `bulk`, when True (looping every address in state.py's touched-address
    cache because no loco was given), downgrades a `lights_only` lookup
    finding no light-labeled functions from a hard failure to a skipped
    note — a locomotive without any light-labeled function isn't a error
    in that context, unlike naming that same locomotive explicitly.
    """
    try:
        function_numbers = await _resolve_function_numbers(
            address, function, lights_only=lights_only
        )
    except JmriError as exc:
        if bulk and exc.code == "no_light_labeled_functions":
            print(i18n.t("cli.no_light_labeled_functions", name=exc.kwargs.get("name", address)))
            return True
        print(
            i18n.t("cli.throttle_error_address", address=address, message=str(exc)), file=sys.stderr
        )
        return False

    ok = True
    try:
        prefix = await _resolve_prefix(address)
        await client.acquire_throttle(cli_throttle_id(address), address, prefix)
    except JmriError as exc:
        print(
            i18n.t("cli.throttle_error_address", address=address, message=str(exc)), file=sys.stderr
        )
        return False
    for n in function_numbers:
        try:
            data = await client.set_function(cli_throttle_id(address), n, state)
            reported = data.get(f"F{n}", state)
            _state.update_address(address, functions={n: reported})
            print(f"address={address} F{n}={'on' if reported else 'off'}")
        except JmriError as exc:
            print(
                i18n.t("cli.throttle_error_function", function=n, message=str(exc)), file=sys.stderr
            )
            ok = False
    return ok


async def _throttle_set_functions(
    args: argparse.Namespace, *, state: bool, client: JmriWsClient | None = None
) -> int:
    """Shared body for throttle_on/throttle_off.

    With no `args.loco`, falls back to state.py's local touched-address
    cache — same "loco optional, defaults to every known locomotive"
    pattern as `engine-start`/`engine-stop`/`stop`, not mandatory in the
    shell either. `args.function` (number/label fragment/None) is applied
    identically to every targeted address.
    """
    bulk = not args.loco
    if args.loco:
        try:
            addresses = [await _resolve_address(args.loco)]
        except JmriError as exc:
            print(i18n.error(exc), file=sys.stderr)
            return 1
    else:
        addresses = [int(a) for a in _state.load_state()]
        if not addresses:
            print(i18n.t("cli.throttle_no_locos_touched"))
            return 0

    lights_only = getattr(args, "lights_only", False)
    ok = True
    try:
        async with _client_scope(client) as c:
            for address in addresses:
                if not await _set_functions_one(
                    address,
                    args.function,
                    state=state,
                    lights_only=lights_only,
                    client=c,
                    bulk=bulk,
                ):
                    ok = False
            if client is None:
                # One-shot mode: this connection closes right after the
                # `with` block exits, and JMRI releases every throttle it
                # holds the instant that happens (see module docstring).
                # Releasing while a function is still active leaves the
                # decoder in an unpredictable state (issue #59, verified
                # live) exactly like an explicit `release` does — same
                # settle delay applies here before the implicit release,
                # not just before an explicit one.
                any_active = any(
                    on
                    for info in c.all_throttle_states().values()
                    for on in info.get("functions", {}).values()
                )
                if any_active:
                    await asyncio.sleep(RELEASE_FUNCTION_SETTLE_DELAY_SECONDS)
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1
    return 0 if ok else 1


async def throttle_on(args: argparse.Namespace, *, client: JmriWsClient | None = None) -> int:
    """Turn one or more decoder functions on, for one loco or every touched loco.

    `args.function` may be a number (F0-F28), a fragment of a roster-set
    function label ("phares" matches a label containing it), or omitted
    entirely to turn on every labeled function for this loco. There is no
    F0-is-headlight fallback: F-number meaning is decoder/roster-specific,
    not a protocol guarantee (see the jmri-mcp package's jmri_mcp.tools.throttle
    module, set_function docstring) — an unlabeled loco with no function number given is a
    clear error asking for one, not a guess.

    With no `args.loco`, this falls back to state.py's local
    touched-address cache and applies `args.function` to every one of
    them — same "loco optional, defaults to every known locomotive"
    pattern as `engine-start`/`engine-stop`/`stop`, not mandatory in the
    shell either.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every locomotive in state.py's local
            touched-address cache) and `args.function` (number, label
            fragment, or None).
        client: Shared connection when called from the interactive shell;
            None (default) opens and closes a fresh one-shot connection.

    Returns:
        0 if every resolved function confirmed on for every targeted loco
        (or none were touched, with no `args.loco` given), 1 if JMRI is
        unreachable, nothing resolves, or any command was rejected.
    """
    return await _throttle_set_functions(args, state=True, client=client)


async def throttle_off(args: argparse.Namespace, *, client: JmriWsClient | None = None) -> int:
    """Turn one or more decoder functions off, for one loco or every touched loco.

    See throttle_on for `args.function` rules and the no-`args.loco`
    cache-fallback behavior.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every locomotive in state.py's local
            touched-address cache) and `args.function` (number, label
            fragment, or None).
        client: Shared connection when called from the interactive shell;
            None (default) opens and closes a fresh one-shot connection.

    Returns:
        0 if every resolved function confirmed off for every targeted
        loco (or none were touched, with no `args.loco` given), 1 if JMRI
        is unreachable, nothing resolves, or any command was rejected.
    """
    return await _throttle_set_functions(args, state=False, client=client)


async def _engine_start_one(address: int, prefix: str | None, *, client: JmriWsClient) -> bool:
    """Acquire, face forward, lights on for one address. Returns True on full success."""
    throttle_id = cli_throttle_id(address)
    try:
        resolved_prefix = await _resolve_prefix(address, prefix)
        data = await client.acquire_throttle(throttle_id, address, resolved_prefix)
        # Always send the direction explicitly rather than trusting the
        # acquire reply's "forward" field, which JMRI's documented acquire
        # ack shape (see CLAUDE.md) does NOT guarantee to include - on a
        # connection's first-ever acquire of this throttle, the real
        # current direction often arrives in a separate follow-up push
        # after the ack, not the ack itself. set_direction() already has
        # its own cache-based no-op-skip (only skips when the cache
        # genuinely already agrees), so this is a real send whenever
        # direction is unconfirmed or wrong, and a true no-op otherwise -
        # never a silently-skipped flip (issue #59's actual root cause:
        # `if not data.get("forward", True)` treated "field missing" as
        # "already forward" and skipped the fix on a reversed loco).
        await client.set_direction(throttle_id, True)
        function_numbers = await _resolve_function_numbers(address, None, lights_only=True)
        for n in function_numbers:
            await client.set_function(throttle_id, n, True)
    except JmriError as exc:
        if exc.code == "no_light_labeled_functions":
            function_numbers = []
        else:
            print(
                i18n.t("cli.throttle_error_address", address=address, message=str(exc)),
                file=sys.stderr,
            )
            return False

    _state.update_address(address, speed=data.get("speed"), forward=True)
    print(f"address={address} started (forward, {len(function_numbers)} light function(s) on)")
    return True


async def throttle_engine_start(
    args: argparse.Namespace, *, client: JmriWsClient | None = None
) -> int:
    """Wake up one loco, or every touched loco if none is given: acquire, face forward, lights on.

    The CLI equivalent of the MCP server's prepare_locomotive tool. Does NOT
    start the locomotive moving — follow with `throttle speed` if the user
    also wants it to move. Deliberately named "engine start", not "power
    on"/"start" alone — this project already has `power on/off` for DCC
    system power, a completely different concept (cutting power reaches
    every locomotive regardless of who's driving it; this only ever
    touches one loco's own throttle/lights). Never conflate the two.

    Same "loco optional, defaults to every known locomotive" pattern as
    `engine-stop`: with no `loco`, this always falls back to state.py's
    local touched-address cache (the same list bare `throttle` prints),
    whether called one-shot or from the shell — not mandatory in the
    shell, unlike plain `throttle stop`.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every locomotive in state.py's local
            touched-address cache) and `args.prefix` (optional command
            station prefix, only meaningful with an explicit `loco`).
        client: Shared connection when called from the interactive shell;
            None (default) opens and closes a fresh one-shot connection.

    Returns:
        0 if every targeted loco started cleanly (or none were touched,
        with no `args.loco` given), 1 if JMRI is unreachable or any
        locomotive's startup had a failing step.
    """
    if args.loco:
        try:
            addresses = [await _resolve_address(args.loco)]
        except JmriError as exc:
            print(i18n.error(exc), file=sys.stderr)
            return 1
    else:
        addresses = [int(a) for a in _state.load_state()]
        if not addresses:
            print(i18n.t("cli.throttle_no_locos_touched"))
            return 0

    ok = True
    try:
        async with _client_scope(client) as c:
            for address in addresses:
                if not await _engine_start_one(address, args.prefix, client=c):
                    ok = False
            if client is None:
                # One-shot mode: this connection closes right after the
                # `with` block exits, and JMRI releases every throttle it
                # holds the instant that happens (see module docstring).
                # engine-start was never going to keep the throttle held
                # outside the shell either way (the lights/direction it
                # set are decoder state that persists after release, that
                # is the whole point) — but releasing right after turning
                # lights on is exactly the same unsafe-flip bug as
                # throttle_on's one-shot path (issue #59, verified live),
                # so the same settle delay applies before this connection
                # closes.
                any_active = any(
                    on
                    for info in c.all_throttle_states().values()
                    for on in info.get("functions", {}).values()
                )
                if any_active:
                    await asyncio.sleep(RELEASE_FUNCTION_SETTLE_DELAY_SECONDS)
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1
    return 0 if ok else 1


async def _engine_stop_one(address: int, *, client: JmriWsClient) -> bool:
    """Ramp down, face forward, lights off, release for one address. Returns True on full success."""
    throttle_id = cli_throttle_id(address)
    ok = True
    c = client
    was_acquired = throttle_id in c._throttles
    if was_acquired:
        info = c.throttle_state(throttle_id) or {}
        current_fraction = info.get("speed") or 0.0
        rampdown = current_fraction * STOP_LOCOMOTIVE_RAMPDOWN_SECONDS_AT_FULL_SPEED
        try:
            await _execute_speed_change(
                c,
                throttle_id,
                target_forward=True,
                target_fraction=0.0,
                rampup=0.0,
                rampdown=rampdown,
                hold_seconds=None,
            )
        except JmriError as exc:
            print(
                i18n.t("cli.throttle_error_address", address=address, message=str(exc)),
                file=sys.stderr,
            )
            ok = False

    try:
        function_numbers = await _resolve_function_numbers(address, None, lights_only=True)
    except JmriError as exc:
        function_numbers = []
        if exc.code != "no_light_labeled_functions":
            print(
                i18n.t("cli.throttle_error_address", address=address, message=str(exc)),
                file=sys.stderr,
            )
            ok = False

    lights_ok = True
    if function_numbers:
        try:
            prefix = await _resolve_prefix(address)
            await c.acquire_throttle(throttle_id, address, prefix)
        except JmriError as exc:
            print(
                i18n.t("cli.throttle_error_address", address=address, message=str(exc)),
                file=sys.stderr,
            )
            ok = False
            lights_ok = False
            function_numbers = []
    for n in function_numbers:
        try:
            await c.set_function(throttle_id, n, False)
        except JmriError as exc:
            print(
                i18n.t("cli.throttle_error_function", function=n, message=str(exc)), file=sys.stderr
            )
            ok = False
            lights_ok = False

    # Immutable rule, verified directly against real JMRI (issue #59):
    # releasing a throttle while ANY function is still active (not just
    # labeled lights, above) leaves the decoder in an unpredictable state,
    # observed live as a flipped direction on the physical loco. So every
    # function this connection's cache still shows as on is turned off too,
    # regardless of label, right before release.
    state = c.throttle_state(throttle_id) or {}
    remaining_active = sorted(n for n, on in state.get("functions", {}).items() if on)
    for n in remaining_active:
        try:
            await c.set_function(throttle_id, n, False)
        except JmriError as exc:
            print(
                i18n.t("cli.throttle_error_function", function=n, message=str(exc)), file=sys.stderr
            )
            ok = False
            lights_ok = False

    # JMRI's ack only confirms the WS message was received, not that the
    # DCC command has reached the decoder yet — releasing right after the
    # ack raced the real command (issue #59, verified live).
    await asyncio.sleep(RELEASE_FUNCTION_SETTLE_DELAY_SECONDS)
    try:
        await c.release_throttle(throttle_id)
    except JmriError as exc:
        if not lights_ok:
            print(
                i18n.t("cli.throttle_error_address", address=address, message=str(exc)),
                file=sys.stderr,
            )
            ok = False

    _state.update_address(address, speed=0.0, forward=True)
    print(f"address={address} stopped (forward, lights off, released)")
    return ok


async def throttle_engine_stop(
    args: argparse.Namespace, *, client: JmriWsClient | None = None
) -> int:
    """Put one loco to rest, or every touched loco if none is given: ramp down, forward, lights off, release.

    The CLI equivalent of the MCP server's park_locomotive/
    park_all_locomotives tools — same "loco optional, defaults to every
    known locomotive" philosophy as plain `throttle stop`. Unlike
    `throttle_stop`, `loco` is never mandatory, not even inside the shell:
    with no `loco`, this always targets state.py's local touched-address
    cache (the same list `jmri-cli throttle` bare prints), whether called
    one-shot or from the shell — that cache, not the shell's own
    in-memory acquired throttles, is what a user means by "every known
    locomotive" (it's disk-persisted, survives across shell restarts, and
    is exactly what the shell's own bare `throttle` status table reads).
    Rampdown duration scales with each loco's current speed (proportionally
    shorter for a loco already slow/stopped, up to
    STOP_LOCOMOTIVE_RAMPDOWN_SECONDS_AT_FULL_SPEED at full speed) — not a
    fixed wait. Unlike plain `throttle stop`, this also faces each loco
    forward, turns off its light-related functions, and releases its
    throttle; use plain `throttle stop` for a mid-run pause instead.
    Deliberately named "engine stop", not "power off" — see
    throttle_engine_start's docstring for why that name is reserved for
    DCC system power, a different concept entirely.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, fragment, or
            DCC address, or None for every locomotive in state.py's local
            touched-address cache).
        client: Shared connection when called from the interactive shell;
            None (default) opens and closes a fresh one-shot connection.

    Returns:
        0 if every targeted loco stopped cleanly (or none were touched,
        with no `args.loco` given), 1 if JMRI is unreachable or any
        locomotive's shutdown had a failing step.
    """
    if args.loco:
        try:
            addresses = [await _resolve_address(args.loco)]
        except JmriError as exc:
            print(i18n.error(exc), file=sys.stderr)
            return 1
    else:
        addresses = [int(a) for a in _state.load_state()]
        if not addresses:
            print(i18n.t("cli.throttle_no_locos_touched"))
            return 0

    ok = True
    try:
        async with _client_scope(client) as c:
            for address in addresses:
                if not await _engine_stop_one(address, client=c):
                    ok = False
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1
    return 0 if ok else 1


async def throttle_function(args: argparse.Namespace) -> int:
    """Print a locomotive's user-labeled decoder functions (F0-F28).

    Identical to `roster functions <name>`, reachable from the `throttle`
    group too since that's where a user looking to run `throttle on`/`off`
    is most likely to look first for "what functions does this loco have?".
    Read-only — no JMRI WebSocket/throttle connection involved, just the
    roster HTTP read.

    Args:
        args: Parsed CLI arguments; uses `args.loco` (name, a fragment of
            it, or a DCC address).

    Returns:
        0 on success (including no labeled functions), 1 if JMRI is
        unreachable or `args.loco` is ambiguous or matches no roster entry.
    """
    try:
        roster = await get_roster()
        entry = resolve_roster_entry(args.loco, roster)
        labels = await get_roster_function_labels(entry["name"])
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1

    print(f"{entry['name']} (address={entry['address']})")
    if not labels:
        print(i18n.t("cli.no_labeled_functions"))
        return 0
    rows = [[f"F{n}", labels[n]] for n in sorted(labels)]
    print(tabulate(rows, headers=[i18n.t("headers.function"), i18n.t("headers.label")]))
    return 0


def _format_sniff_data(msg_type: str, data) -> str:
    """Compact a JMRI message's data for one-line display.

    Throttle messages list every function key (F0-F68) even when only one
    changed, which drowns the field that actually changed — collapse them
    to just the functions currently ON, dropped entirely if none are.

    Args:
        msg_type: JMRI's message "type" field (e.g. "throttle", "pong").
        data: JMRI's message "data" field, of whatever shape `msg_type` implies.

    Returns:
        A JSON string of `data`, with active F<n> fields collapsed into a
        single "functions_on" list when `msg_type` is "throttle".
    """
    if msg_type == "throttle" and isinstance(data, dict):
        data = dict(data)
        active_functions = sorted(
            (k for k, v in data.items() if k[0] == "F" and k[1:].isdigit() and v),
            key=lambda k: int(k[1:]),
        )
        for key in list(data):
            if key[0] == "F" and key[1:].isdigit():
                del data[key]
        if active_functions:
            data["functions_on"] = active_functions
    return json.dumps(data)


async def throttle_sniff(args: argparse.Namespace) -> int:
    """Dump every JMRI WebSocket message on this connection until Ctrl-C.

    With no --address, this only sees hello/pong and whatever this
    connection itself triggers. Pass --address (repeatable) to also acquire
    those locos first — JMRI then pushes every state change on them from
    ANY client (other MCP sessions, JMRI panels, throttle apps) to this
    connection too, which is the point: watching what's actually moving on
    the layout, not just what this tool sends. Keepalive pong messages are
    hidden by default (--show-pong to include them) since they carry no
    information and fire every few seconds regardless of layout activity.

    Args:
        args: Parsed CLI arguments; uses `args.address` (list of DCC
            addresses to acquire first, or None) and `args.show_pong`
            (whether to print keepalive pong messages).

    Returns:
        0 on a clean Ctrl-C exit, 1 if the connection itself errors out.
    """

    async def on_message(msg_type: str, data) -> None:
        if msg_type == "pong" and not args.show_pong:
            return
        ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(f"[{ts}] {msg_type}: {_format_sniff_data(msg_type, data)}")

    client = JmriWsClient(on_message=on_message)
    try:
        await client.connect()
        for address in args.address or []:
            try:
                prefix = await _resolve_prefix(address)
                await client.acquire_throttle(
                    f"{SNIFF_THROTTLE_ID_PREFIX}{address}", address, prefix
                )
                print(i18n.t("cli.sniff_acquired_for_observation", address=address))
            except JmriError as exc:
                print(
                    i18n.t(
                        "cli.throttle_warning_could_not_acquire", address=address, message=str(exc)
                    ),
                    file=sys.stderr,
                )

        print(i18n.t("cli.sniff_listening"), file=sys.stderr)
        while True:
            await asyncio.sleep(IDLE_POLL_SECONDS)
    except JmriError as exc:
        print(i18n.error(exc), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await client.close()
    return 0
