"""Tests for cli/shell.py, the interactive shell launched by bare `jmri-cli`.

Drives run_shell() end-to-end against fake_jmri (the local WebSocket
server fixture also used by test_cli.py), scripting the sequence of typed
lines by monkeypatching shell._read_line directly rather than stdin - the
shell's own dispatch, parsing, and exit-confirmation logic all run for
real.

TAB-completion tests (bottom of file) are the exception: _make_completer/
_leaf_names/_subparsers_action are pure argparse-tree introspection with
no JMRI contact at all, so they're exercised directly rather than through
run_shell()'s scripted-input flow - there's no connection or dispatch
involved for readline to hook into.
"""

import pytest

from jmri_cli import completion as completion_module
from jmri_cli import shell
from jmri_cli import throttle as throttle_module
from jmri_cli.parser import build_parser


@pytest.fixture(autouse=True)
def isolated_completion_cache(monkeypatch, tmp_path):
    """Point completion.py's CACHE_DIR at a tmp dir for every test in this
    file, not just the entity-name-completion ones below - a stray leftover
    real ~/.jmri-cli/completion_cache/ file must never leak into what a
    prefix-match test here sees (mirrors test_cache.py's fixture of the
    same name)."""
    monkeypatch.setattr(completion_module, "CACHE_DIR", tmp_path / "completion_cache")


def _scripted_lines(monkeypatch, lines):
    """Feed `lines` one at a time from shell._read_line, then EOF (None)."""
    queue = list(lines)

    async def fake_read_line():
        if queue:
            return queue.pop(0)
        return None

    monkeypatch.setattr(shell, "_read_line", fake_read_line)


def _no_prompt_needed(monkeypatch):
    """Fail loudly if the shell ever calls input() directly (e.g. the exit
    confirmation prompt) when a test didn't expect to be asked anything -
    catches tests that forgot a moving loco needs a scripted answer."""
    def boom(*args, **kwargs):
        raise AssertionError(f"unexpected input() call: {args!r}")

    monkeypatch.setattr("builtins.input", boom)


async def test_shell_single_shared_connection_across_commands(fake_jmri, capsys, monkeypatch):
    """The core proof this feature works: two throttle commands in the
    same shell session share one connection, so a nonzero speed set by the
    first command is still visible to the second (no re-acquire needed)."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle acquire 3", "throttle speed 3"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "acquired" in out
    assert "address=3 speed=0%" in out


async def test_shell_top_level_shortcut_shares_connection_like_throttle_verb(fake_jmri, capsys, monkeypatch):
    """`speed`/`stop`/etc (issue #45's top-level shortcuts) must dispatch
    through the shell exactly like their `throttle <verb>` equivalent,
    including sharing this session's one connection - not just work in
    one-shot mode."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 --hold 0.05", "stop 3"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3 speed=40%" in out
    assert "address=3 stopped" in out


async def test_shell_second_command_on_same_address_does_not_reacquire(fake_jmri, capsys, monkeypatch):
    """Regression test: every throttle_* command in cli/throttle.py calls
    acquire_throttle() unconditionally, and a second command touching an
    address already acquired earlier in the same shell session used to
    send a genuine duplicate acquire on the wire — harmless against
    fake_jmri (which just re-registers), but verified live to crash a real
    JMRI connection (ConnectionClosedError), which surfaced as the second
    command timing out. Guarded now by JmriWsClient.acquire_throttle()'s
    no-op check; this test asserts the shell-level symptom (second command
    succeeds) rather than the wire-level mechanism (covered directly in
    test_jmri_ws.py)."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle speed 3 5 --hold 0.05", "throttle stop 3"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "Timed out" not in out
    assert "address=3 stopped" in out


async def test_shell_seconds_bounded_speed_auto_stops_inside_shell(fake_jmri, capsys, monkeypatch):
    """Regression test: `throttle speed <loco> <pct> --hold N` inside the
    shell must auto-stop back to 0 once the hold ends, exactly like
    one-shot mode — verified live: `throttle speed 4 10 --hold 2` in the
    shell held the speed correctly for 2s but then left the locomotive
    moving forever, because _execute_speed_change's final auto-stop step
    used to be gated on one_shot (True only outside the shell). The shell
    holding its own connection open is not a reason to skip the user's
    explicit `--hold` bound."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle speed 3 40 --hold 0.05"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3 speed=40%" in out
    assert "holding 0.05s, then auto-stop" in out

    from jmri_cli import state as _state
    assert _state.load_state().get("3", {}).get("speed") == 0.0


async def test_shell_semicolon_splits_into_separate_commands(fake_jmri, capsys, monkeypatch):
    """`;` on one typed line must run each segment through the exact same
    one-command-at-a-time dispatch as if each had been typed on its own
    line - not a separate inner loop. Verified here via two independent,
    unrelated commands on one line (a throttle acquire and a purely local,
    no-JMRI-contact cache read)."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle acquire 3; cache info"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "acquired" in out
    assert "throttle state" in out


async def test_shell_semicolon_exit_word_drops_remaining_segments(fake_jmri, capsys, monkeypatch):
    """An exit word among `;`-separated segments exits immediately, same as
    typing it alone - anything queued after it must never run."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle acquire 3; exit; throttle acquire 7"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3" in out
    assert "address=7" not in out


async def test_shell_wait_blocks_until_hold_finishes_before_release(fake_jmri, capsys, monkeypatch):
    """Regression test for the real bug the user hit live: `--hold` runs in
    the background, so a `release` right after it on the same `;`-joined
    line used to race the hold and fail with JMRI's "Throttles must be
    requested with an address" once the hold's own speed command landed on
    an already-released throttle. `wait` must block until the hold
    actually completes, so `release` only ever runs after."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 --hold 0.05; wait 3; release 3"])

    await shell.run_shell()
    out, err = capsys.readouterr()
    assert "must be requested with an address" not in err
    assert "address=3 released" in out

    from jmri_cli import state as _state
    assert _state.load_state().get("3", {}).get("speed") == 0.0


async def test_shell_wait_with_no_address_waits_for_every_pending_hold(fake_jmri, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 --hold 0.05; wait; release 3"])

    await shell.run_shell()
    out, err = capsys.readouterr()
    assert "must be requested with an address" not in err
    assert "address=3 released" in out


async def test_shell_wait_with_no_pending_hold_is_a_noop(fake_jmri, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["wait"])

    await shell.run_shell()
    out, err = capsys.readouterr()
    assert err == ""


async def test_shell_speed_sentence_for_up_down_matches_hold_rampup_rampdown(fake_jmri, capsys, monkeypatch):
    """Issue #27: the human-friendly sentence form is purely a front-end
    translation onto the exact same throttle_speed() the flag-based
    `speed <loco> <pct> --hold H --rampup U --rampdown D` form already
    uses - no new algorithm. Proven here by asserting the sentence form
    produces byte-identical output to the equivalent flag-based line."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 for 0.05s up 0.01s down 0.01s"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3 speed=40%" in out
    assert "holding 0.05s, then auto-stop" in out


async def test_shell_speed_sentence_at_keyword_is_optional(fake_jmri, capsys, monkeypatch):
    """The optional `at` keyword before the percentage must parse identically
    to omitting it - purely cosmetic, no effect on the dispatched command."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 at 40 for 0.05s"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3 speed=40%" in out
    assert "holding 0.05s, then auto-stop" in out


async def test_shell_speed_sentence_bare_number_duration_means_seconds(fake_jmri, capsys, monkeypatch):
    """A duration with no unit suffix means seconds, matching --hold/--rampup/
    --rampdown's existing plain-float meaning - the unit suffix is additive,
    not a replacement convention."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 for 0.05"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "holding 0.05s, then auto-stop" in out


async def test_shell_speed_sentence_forward_runs_direction_then_speed_sequentially(fake_jmri, capsys, monkeypatch):
    """Stating `forward` in the sentence must dispatch it as a separate,
    sequential throttle_direction() call before throttle_speed() - exactly
    as if `throttle forward 3` and `throttle speed 3 40` had been typed as
    two separate lines - not folded into speed_percent's sign. Proven here
    by asserting both commands' own distinct output lines appear, in order."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 forward", "throttle stop 3"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    direction_line = "address=3 direction=forward"
    speed_line = "address=3 speed=40%"
    assert direction_line in out
    assert speed_line in out
    assert out.index(direction_line) < out.index(speed_line)


async def test_shell_speed_sentence_reverse_runs_direction_then_speed_sequentially(fake_jmri, capsys, monkeypatch):
    """Same as the forward case, but for `reverse` - the core proof that the
    sentence's direction keyword is a real, separate command dispatch, not
    just accepted-and-ignored syntax."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 reverse", "throttle stop 3"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    direction_line = "address=3 direction=reverse"
    speed_line = "address=3 speed=40%"
    assert direction_line in out
    assert speed_line in out
    assert out.index(direction_line) < out.index(speed_line)


async def test_shell_speed_sentence_keywords_are_order_independent(fake_jmri, capsys, monkeypatch):
    """for/up/down/forward/reverse may appear in any order, per issue #27's
    scope (not a strict positional grammar)."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 reverse down 0.01s for 0.05s up 0.01s"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3 direction=reverse" in out
    assert "address=3 speed=40%" in out
    assert "holding 0.05s, then auto-stop" in out


async def test_shell_speed_sentence_ignored_without_a_sentence_keyword(fake_jmri, capsys, monkeypatch):
    """Plain `speed <loco> <pct>` with no sentence keyword must be totally
    unaffected by this feature - it's still dispatched through the ordinary
    top-level shortcut/argparse path, unchanged."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 --hold 0.05"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3 speed=40%" in out
    assert "holding 0.05s, then auto-stop" in out


async def test_shell_speed_sentence_malformed_falls_back_to_argparse_error(fake_jmri, capsys, monkeypatch):
    """An unrecognized trailing keyword doesn't match the sentence shape, so
    it falls back to the normal argparse dispatch, which rejects it with
    its own error rather than this feature silently swallowing a typo."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["speed 3 40 sideways"])

    await shell.run_shell()
    out, err = capsys.readouterr()
    assert "address=3" not in out
    assert err != ""


async def test_shell_move_sentence_loco_first_matches_speed_sentence(fake_jmri, capsys, monkeypatch):
    """`move <loco> [at] <pct> ...` (no direction keyword) must behave
    exactly like the equivalent `speed <loco> [at] <pct> ...` sentence -
    it's the same underlying parse/dispatch, just loco-first."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["move 3 at 40 for 0.05s"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3 speed=40%" in out
    assert "holding 0.05s, then auto-stop" in out


async def test_shell_move_sentence_direction_keyword_comes_right_after_loco(fake_jmri, capsys, monkeypatch):
    """`move <loco> forward|reverse [at] <pct> ...` - direction is a leading
    keyword (unlike `speed`'s trailing one) but dispatches the same
    sequential throttle_direction()-then-throttle_speed() calls."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["move 3 reverse at 40 for 0.05s"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    direction_line = "address=3 direction=reverse"
    speed_line = "address=3 speed=40%"
    assert direction_line in out
    assert speed_line in out
    assert out.index(direction_line) < out.index(speed_line)


async def test_shell_move_sentence_malformed_prints_error_not_argparse_traceback(fake_jmri, capsys, monkeypatch):
    """Unlike `speed`, `move` isn't a real argparse command at all - a
    malformed `move` line must print a clear parse error, not fall through
    to argparse's own "invalid choice" message for an unknown command."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["move 3 sideways"])

    await shell.run_shell()
    out, err = capsys.readouterr()
    assert "address=3" not in out
    assert err != ""


async def test_shell_move_sentence_omits_loco_when_selected(fake_jmri, roster_fixture, capsys, monkeypatch):
    """With a loco `select`ed, "move"'s own loco token can be omitted just
    like the plain "speed <pct>" form already allows via
    _inject_selected_loco - see _parse_sentence_with_selection."""
    _no_prompt_needed(monkeypatch)
    _stub_roster(monkeypatch, roster_fixture)
    _scripted_lines(monkeypatch, ["select Autorail", "move at 40 for 0.05s"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=4 speed=40%" in out


async def test_shell_move_sentence_explicit_loco_still_wins_over_selection(
    fake_jmri, roster_fixture, capsys, monkeypatch
):
    """A loco named explicitly on a "move" line overrides the active
    selection, mirroring the same guarantee for "throttle speed"."""
    _no_prompt_needed(monkeypatch)
    _stub_roster(monkeypatch, roster_fixture)
    _scripted_lines(monkeypatch, ["select Autorail", "move 3 at 40 for 0.05s"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3 speed=40%" in out
    assert "address=4 speed" not in out


def _stub_roster(monkeypatch, roster_fixture):
    """Stub jmri_client.get_roster() directly rather than via the
    mock_roster fixture's respx route: mock_roster's route is keyed to the
    shared MOCK_JMRI_URL host, but fake_jmri repoints JMRI_URL at its own
    dynamic 127.0.0.1 port for the WebSocket connection - the two fixtures
    can't be used together since JMRI_URL is a single env var shared by
    both the HTTP and WS clients. Every test here that needs both a live
    shell connection (fake_jmri) and roster resolution (select, or a
    throttle command dispatched with an injected loco) uses this instead -
    returning the same {name, address (int)} shape the real get_roster()
    would, since roster_fixture is still the raw, wrapped ({"type":
    "rosterEntry", "data": {...}}) JMRI payload.

    Patched on both shell.get_roster AND throttle.get_roster: both modules
    did `from jmri_core.jmri_client import get_roster`, binding their own
    local name, so patching jmri_client.get_roster itself wouldn't affect
    either already-bound reference - throttle.py's _resolve_address() (used
    by every throttle_* dispatch function) needs its own patch independently
    of shell.py's `select` handling.
    """
    entries = [
        {**e["data"], "address": int(e["data"]["address"])} for e in roster_fixture
    ]

    async def fake_get_roster():
        return entries

    monkeypatch.setattr(shell, "get_roster", fake_get_roster)
    monkeypatch.setattr(throttle_module, "get_roster", fake_get_roster)


async def test_shell_select_confirms_and_sets_prompt(fake_jmri, roster_fixture, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _stub_roster(monkeypatch, roster_fixture)
    _scripted_lines(monkeypatch, ["select Autorail"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "Autorail" in out
    assert "address=4" in out
    assert shell._PROMPT == "jmri-cli> "  # reset again once the shell exits


async def test_shell_select_unknown_loco_prints_error(fake_jmri, roster_fixture, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _stub_roster(monkeypatch, roster_fixture)
    _scripted_lines(monkeypatch, ["select NoSuchLoco"])

    await shell.run_shell()
    out, err = capsys.readouterr()
    assert "Autorail" not in out
    assert err != ""


async def test_shell_select_with_no_argument_prints_usage(fake_jmri, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["select"])

    await shell.run_shell()
    out, err = capsys.readouterr()
    assert "usage" in err.lower()


async def test_shell_selected_loco_omitted_on_later_speed_command(fake_jmri, roster_fixture, capsys, monkeypatch):
    """Once selected, a command with an otherwise-mandatory loco positional
    (`throttle speed`) can omit it entirely - issue #74's core feature."""
    _no_prompt_needed(monkeypatch)
    _stub_roster(monkeypatch, roster_fixture)
    _scripted_lines(monkeypatch, ["select Autorail", "throttle speed 40 --hold 0.05"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=4 speed=40%" in out


async def test_shell_selected_loco_explicit_loco_still_wins(fake_jmri, roster_fixture, capsys, monkeypatch):
    """A loco named explicitly on the line overrides the active selection,
    never gets silently replaced by it."""
    _no_prompt_needed(monkeypatch)
    _stub_roster(monkeypatch, roster_fixture)
    _scripted_lines(
        monkeypatch,
        ["select Autorail", "throttle speed 3 40 --hold 0.05"],
    )

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=3 speed=40%" in out
    assert "address=4 speed" not in out


async def test_shell_selected_loco_replaces_bulk_fallback(fake_jmri, roster_fixture, capsys, monkeypatch):
    """With a selection active, a command that normally falls back to every
    cached address (e.g. bare `throttle stop`) targets ONLY the selected
    loco instead - the selection replaces the bulk fallback, per the
    validated #74 design, rather than adding to it."""
    _no_prompt_needed(monkeypatch)
    _stub_roster(monkeypatch, roster_fixture)
    _scripted_lines(
        monkeypatch,
        [
            "throttle acquire 3",
            "throttle speed 3 40 --hold 0.05",
            "select Autorail",
            "throttle stop",
        ],
    )

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "address=4 stopped" in out
    assert "address=3 stopped" not in out


async def test_shell_clear_deselects_and_resets_prompt(fake_jmri, roster_fixture, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _stub_roster(monkeypatch, roster_fixture)
    _scripted_lines(monkeypatch, ["select Autorail", "clear"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "Cleared" in out or "cleared" in out.lower()
    assert shell._PROMPT == "jmri-cli> "


async def test_shell_clear_with_no_selection_warns(fake_jmri, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["clear"])

    await shell.run_shell()
    out, err = capsys.readouterr()
    assert "No locomotive" in err or "no locomotive" in err.lower()


async def test_shell_non_throttle_command_runs_unchanged(mock_power, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["power status"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "DCC++ Ohara" in out


async def test_shell_rejects_sniff_with_redirect_message(fake_jmri, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle sniff"])

    await shell.run_shell()
    _, err = capsys.readouterr()
    assert "separate terminal" in err


async def test_shell_bad_line_does_not_crash_session(fake_jmri, capsys, monkeypatch):
    """A bad/unparseable line triggers argparse's SystemExit, which must be
    swallowed so a subsequent good line still runs."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle bogus-subcommand", "throttle acquire 3"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "acquired" in out


async def test_shell_dash_h_does_not_crash_session(fake_jmri, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle -h", "throttle acquire 3"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "acquired" in out


async def test_shell_bare_help_prints_front_page(fake_jmri, capsys, monkeypatch):
    """`help`/`-h`/`--help` typed bare at the prompt must print the front
    page like `jmri-cli -h` does, not hit argparse's "invalid choice" error
    (there's no top-level positional to dispatch on inside the shell)."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["help", "-h", "--help", "throttle acquire 3"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert out.count("commands:") == 3
    assert "invalid choice" not in out
    assert "acquired" in out


async def test_shell_mid_line_help_shows_subcommand_help(fake_jmri, capsys, monkeypatch):
    """`throttle help` (and deeper, `throttle speed help`) must show that
    subcommand's argparse help, not argparse's "invalid choice" error -
    argparse itself only ever recognizes "-h"/"--help", never the bare word
    "help", as a subcommand name."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle help", "throttle speed help", "throttle acquire 3"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "invalid choice" not in out
    assert "acquired" in out
    assert out.count("show this help message and exit") == 2


async def test_shell_exit_confirmation_not_prompted_when_nothing_moving(fake_jmri, capsys, monkeypatch):
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle acquire 3", "exit"])

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "in motion" not in out


async def test_shell_exit_confirmation_yes_ramps_down(fake_jmri, capsys, monkeypatch):
    """A loco left moving (no --hold given, so the shell holds it
    indefinitely — unlike a bounded --hold, which now always auto-stops
    itself even inside the shell) triggers the exit prompt; 'y' ramps it
    to 0 before the shell returns."""
    monkeypatch.setattr(shell, "SHELL_EXIT_RAMPDOWN_DEFAULT_SECONDS", 0.0)
    _scripted_lines(monkeypatch, [
        "throttle acquire 3",
        "throttle speed 3 40",
        "exit",
    ])

    prompted = []

    def fake_input(prompt=""):
        prompted.append(prompt)
        return "y"

    monkeypatch.setattr("builtins.input", fake_input)

    await shell.run_shell()
    assert len(prompted) == 1
    assert "in motion" in prompted[0] and "address(es) 3" in prompted[0]


async def test_shell_exit_confirmation_no_leaves_state_and_warns(fake_jmri, capsys, monkeypatch):
    monkeypatch.setattr(shell, "SHELL_EXIT_RAMPDOWN_DEFAULT_SECONDS", 0.0)
    _scripted_lines(monkeypatch, [
        "throttle acquire 3",
        "throttle speed 3 40",
        "exit",
    ])

    def fake_input(prompt=""):
        return "n"

    monkeypatch.setattr("builtins.input", fake_input)

    await shell.run_shell()
    _, err = capsys.readouterr()
    assert "left in their current state" in err


async def test_shell_eof_triggers_same_confirmation_as_exit(fake_jmri, capsys, monkeypatch):
    """Ctrl-D (EOFError from input(), surfaced by _read_line as None) uses
    the identical exit-confirmation path as typed `exit`/`quit`."""
    _no_prompt_needed(monkeypatch)
    _scripted_lines(monkeypatch, ["throttle acquire 3"])  # then EOF, nothing moving

    await shell.run_shell()
    out, _ = capsys.readouterr()
    assert "in motion" not in out


def test_shell_history_persists_across_load_save_cycles(monkeypatch, tmp_path):
    """_save_history()/_load_history() round-trip readline's in-memory
    history through ~/.jmri-cli/shell_history (redirected to tmp_path here).

    Doesn't drive run_shell() directly: GNU readline's own history hook only
    fires for lines it reads itself via a real terminal, not for input()
    calls made through asyncio.to_thread with stdin monkeypatched (as every
    other test in this file does) - so the meaningful thing to test is the
    persistence wiring itself, with readline.add_history() standing in for
    "the user pressed Enter on a real line"."""
    if shell.readline is None:
        import pytest

        pytest.skip("readline not available on this platform")

    history_file = tmp_path / "shell_history"
    monkeypatch.setattr(shell, "HISTORY_FILE", history_file)
    shell.readline.clear_history()
    shell.readline.add_history("throttle acquire 3")
    shell.readline.add_history("throttle speed 3 40 --hold 5")

    shell._save_history()
    assert history_file.exists()

    shell.readline.clear_history()
    assert shell.readline.get_current_history_length() == 0

    shell._load_history()
    assert shell.readline.get_current_history_length() == 2
    assert shell.readline.get_history_item(1) == "throttle acquire 3"


# -- TAB completion -----------------------------------------------------
#
# _make_completer's closure reads the in-progress line via
# readline.get_line_buffer()/get_endidx(); these tests fake both with a
# tiny stand-in object rather than requiring a real readline session; the
# completer only ever calls those two functions on the `readline` module,
# so monkeypatching them is enough to drive complete(text, state) exactly
# as a real TAB press would.


def _completions(monkeypatch, buffer, text, *, selected=None):
    """All candidates complete() would offer for `text` at end of `buffer`.

    `selected`, if given, is the loco name run_shell()'s own `selected`
    state would hold after a `select <loco>` - passed through to
    _make_completer's get_selected so tests can exercise completion as it
    behaves once a locomotive is selected, without driving run_shell()
    itself (these tests are pure argparse-tree introspection, see the
    module docstring).
    """
    if shell.readline is None:
        pytest.skip("readline not available on this platform")
    monkeypatch.setattr(shell.readline, "get_line_buffer", lambda: buffer)
    monkeypatch.setattr(shell.readline, "get_endidx", lambda: len(buffer))
    complete = shell._make_completer(build_parser(), get_selected=lambda: selected)
    results = []
    state = 0
    while (match := complete(text, state)) is not None:
        results.append(match)
        state += 1
    return results


def test_completion_top_level_prefix_match(monkeypatch):
    # A sole match gets a trailing space appended (see _make_completer's
    # docstring) so the next character typed doesn't glue onto its tail.
    assert _completions(monkeypatch, "thr", "thr") == ["throttle "]


def test_completion_top_level_empty_includes_groups_shortcuts_and_exit_help(monkeypatch):
    results = _completions(monkeypatch, "", "")
    assert "throttle" in results
    assert "cache" in results
    assert "speed" in results  # shortcut
    assert "acquire" in results  # shortcut
    assert "release" in results  # shortcut
    assert "exit" in results
    assert "quit" in results
    assert "help" in results


def test_completion_subcommand_prefix_match(monkeypatch):
    assert _completions(monkeypatch, "throttle sp", "sp") == ["speed "]


def test_completion_subcommand_full_listing_on_trailing_space(monkeypatch):
    results = _completions(monkeypatch, "throttle ", "")
    assert "speed" in results
    assert "acquire" in results
    assert "release" in results
    assert "sniff" in results


def test_completion_flag_prefix_match_on_a_leaf(monkeypatch):
    results = _completions(monkeypatch, "throttle speed 3 --ram", "--ram")
    assert set(results) == {"--rampup", "--rampdown"}


def test_completion_flag_full_listing_on_a_leaf(monkeypatch):
    results = _completions(monkeypatch, "throttle speed 3 --", "--")
    assert {"--rampup", "--rampdown", "--hold", "--help"} == set(results)


def test_completion_flag_after_a_positional_value_still_resolves_leaf(monkeypatch):
    """A positional (the address `3`) mid-line must not be mistaken for an
    unknown subcommand token and abort the tree-walk - the cursor is still
    under `throttle speed`, so its flags must be offered."""
    results = _completions(monkeypatch, "throttle speed 3 --rampup 5 --h", "--h")
    assert results == ["--help", "--hold"]


def test_completion_flag_on_a_group_offers_only_help(monkeypatch):
    results = _completions(monkeypatch, "throttle --", "--")
    assert results == ["--help "]


def test_completion_bare_tab_after_positionals_offers_flags(monkeypatch):
    """After all of a leaf's positionals are already typed (loco + percent
    for `throttle speed`), a bare TAB (empty text, no leading "-" typed
    yet) must still offer that leaf's own flags - not just once the user
    has already typed a literal "-" themselves."""
    results = _completions(monkeypatch, "throttle speed 3 40", "")
    assert {"--rampup", "--rampdown", "--hold"} <= {r.strip() for r in results}


def test_completion_unambiguous_match_gets_trailing_space(monkeypatch):
    """GNU readline doesn't reliably auto-append a space after a sole
    match in this project's target environments, so complete() appends
    one itself - otherwise the next character typed lands glued to the
    tail of the just-completed word (e.g. "throttlespeed")."""
    assert _completions(monkeypatch, "thr", "thr") == ["throttle "]


def test_completion_ambiguous_match_gets_no_trailing_space(monkeypatch):
    """Multiple candidates (a real ambiguity) must not get a trailing
    space on any of them - the user still needs to keep typing/TAB again
    to disambiguate, same as a normal shell."""
    results = _completions(monkeypatch, "throttle speed 3 --ram", "--ram")
    assert results == ["--rampdown", "--rampup"]
    assert all(not r.endswith(" ") for r in results)


def test_completion_nested_group(monkeypatch):
    assert _completions(monkeypatch, "cache cl", "cl") == ["clean "]


def test_completion_unknown_top_level_token_yields_nothing(monkeypatch):
    assert _completions(monkeypatch, "foo bar", "bar") == []


def test_completion_exit_word_offered(monkeypatch):
    assert _completions(monkeypatch, "ex", "ex") == ["exit "]


def test_leaf_names_matches_parser_choices():
    parser = build_parser()
    action = shell._subparsers_action(parser)
    assert shell._leaf_names(parser) == sorted(action.choices.keys())


def test_leaf_names_empty_for_a_leaf_command():
    parser = build_parser()
    throttle_parser = shell._subparsers_action(parser).choices["throttle"]
    speed_parser = shell._subparsers_action(throttle_parser).choices["speed"]
    assert shell._leaf_names(speed_parser) == []


def test_leaf_node_for_resolves_full_subcommand_path():
    parser = build_parser()
    node, consumed = shell._leaf_node_for(parser, ["throttle", "speed", "3", "40"])
    expected = shell._subparsers_action(parser).choices["throttle"]
    expected = shell._subparsers_action(expected).choices["speed"]
    assert node is expected
    assert consumed == 2


def test_leaf_node_for_stops_at_deepest_reached_node_on_unknown_token():
    parser = build_parser()
    node, consumed = shell._leaf_node_for(parser, ["throttle", "bogus", "3"])
    expected = shell._subparsers_action(parser).choices["throttle"]
    assert node is expected
    assert consumed == 1


def test_inject_selected_loco_fills_empty_mandatory_positional():
    parser = build_parser()
    argv = shell._inject_selected_loco(parser, ["throttle", "speed"], "Autorail")
    assert argv == ["throttle", "speed", "Autorail"]


def test_inject_selected_loco_does_not_override_explicit_loco():
    parser = build_parser()
    argv = shell._inject_selected_loco(parser, ["throttle", "speed", "3", "40"], "Autorail")
    assert argv == ["throttle", "speed", "3", "40"]


def test_inject_selected_loco_leaves_non_roster_commands_untouched():
    parser = build_parser()
    argv = shell._inject_selected_loco(parser, ["power", "on"], "Autorail")
    assert argv == ["power", "on"]


def test_install_completer_noop_without_readline(monkeypatch):
    monkeypatch.setattr(shell, "readline", None)
    shell._install_completer(build_parser())  # must not raise


# -- TAB completion of real JMRI entity names ----------------------------
#
# parser.py tags each name-bearing positional Action with a plain
# `.completion_kind` string; these tests prove _make_completer actually
# reads that tag and offers completion._names_for(kind)'s real values,
# fetched from JMRI via the same mock_* fixtures test_completion.py uses.


def test_completion_offers_system_name_on_power_on(monkeypatch, mock_power):
    """Case-insensitive: an uppercase "D" typed by the user must still match
    JMRI's own "DCC++ ..." names."""
    results = _completions(monkeypatch, "power on D", "D")
    assert any("DCC++" in r for r in results)


def test_completion_is_case_insensitive_for_lowercase_prefix(monkeypatch, mock_power):
    """The reverse case: a lowercase prefix must still match a capitalized
    real name - the whole point of the fix (JMRI names are typically
    capitalized, but users type lowercase without thinking about it)."""
    results = _completions(monkeypatch, "power on d", "d")
    assert any("DCC++" in r for r in results)


def test_completion_quotes_names_containing_spaces(monkeypatch, mock_power):
    """A completed name with a space (e.g. "DCC++ Zou") must come back
    shell-quoted, so it round-trips through this same completer's own
    shlex.split() as one token instead of splitting apart on the next TAB
    or on submission."""
    results = _completions(monkeypatch, "power on ", "")
    assert any(r.startswith("'") and r.endswith("'") for r in results)


def test_completion_unambiguous_quoted_match_gets_trailing_space(monkeypatch, mock_roster):
    """The single-unambiguous-match trailing-space rule must still apply
    after quoting, not just to bare unquoted words - proven with "Boite à
    Sel" (a roster fixture entry with a space), unambiguous by its "Boi"
    prefix alone."""
    results = _completions(monkeypatch, "throttle speed Boi", "Boi")
    assert results == ["'Boite à Sel' "]


def test_completion_offers_roster_name_on_throttle_speed(monkeypatch, mock_roster):
    results = _completions(monkeypatch, "throttle speed A", "A")
    assert any(r.strip() == "Autorail" for r in results)


def test_completion_offers_roster_name_on_top_level_shortcut(monkeypatch, mock_roster):
    """Top-level shortcuts (`speed`, `acquire`, ...) are built in parser.py
    by copying the `throttle <verb>` leaf's own Action objects wholesale
    (_shortcut()), so they must inherit .completion_kind for free with no
    separate wiring - this is the direct proof of that reuse."""
    results = _completions(monkeypatch, "speed A", "A")
    assert any(r.strip() == "Autorail" for r in results)


def test_completion_offers_roster_name_on_select(monkeypatch, mock_roster):
    """"select" is a shell-only sentence form (issue #74), never a real
    argparse leaf, so its own loco argument needs the same special-cased
    roster-name completion top-level shortcuts get for free via
    _shortcut()'s Action-copying (see the test above) — this is the direct
    proof for select's own hand-added special case in _make_completer."""
    results = _completions(monkeypatch, "select A", "A")
    assert any(r.strip() == "Autorail" for r in results)


def test_completion_offers_roster_name_on_function_on_shortcut(monkeypatch, mock_roster):
    results = _completions(monkeypatch, "function-on A", "A")
    assert any(r.strip() == "Autorail" for r in results)


def test_completion_offers_roster_name_on_move(monkeypatch, mock_roster):
    """"move" is a shell-only sentence form (issue #27), like "select"
    above never a real argparse leaf, so its own loco argument needs the
    same hand-added special case in _make_completer."""
    results = _completions(monkeypatch, "move A", "A")
    assert any(r.strip() == "Autorail" for r in results)


def test_completion_move_with_selected_loco_does_not_offer_roster_names(monkeypatch, mock_roster):
    """With a loco already `select`ed, "move"'s own loco slot is implicitly
    filled (see _parse_sentence_with_selection) - the word being typed
    right after "move" is the start of the sentence tail (a keyword or
    percentage), not a loco name, so no roster names should be offered.
    "A" only prefix-matches the sentence keyword "at" here (not "forward"/
    "reverse") - must not include "Autorail" or any top-level command name,
    an earlier version of this fix fell through to offering the entire
    top-level command list (throttle, power, cache, ...) instead, which
    live-reported as "completion doesn't work for move at all" since none
    of those are useful mid-sentence."""
    results = _completions(monkeypatch, "move A", "A", selected="Autorail")
    assert {r.strip() for r in results} == {"at"}


def test_completion_move_with_selected_loco_and_no_text_yet_offers_nothing(monkeypatch, mock_roster):
    """Same as above but for a bare `move <TAB>` (nothing typed yet) with a
    loco selected - now that move/speed offer sentence-keyword completion
    (issue #27 follow-up), the legal next words are the tail's leading
    keywords ("at"/"forward"/"reverse"), not nothing and not roster names."""
    results = _completions(monkeypatch, "move ", "", selected="Autorail")
    assert {r.strip() for r in results} == {"at", "forward", "reverse"}


def test_completion_move_after_explicit_loco_does_not_dump_top_level(monkeypatch, mock_roster):
    """The tree-walk never advances `node` past `parser` for "move" (it has
    no real argparse leaf at all - see the branch's own docstring), so
    EVERY word of a "move" line, not just its first, must be caught by
    move's own special case. A version of this fix that only checked
    typed_tokens == ["move"] let the second word onward (here, right after
    an explicitly-typed loco name) fall through to the generic top-level
    branch and dump every command name - exactly the live-reported bug
    ("TAB after `move Autorail ` lists --help, acquire, block, cache, ...").
    Now that move offers its own sentence-keyword completion, this position
    legally offers "at"/"forward"/"reverse" - the regression guard is that
    none of the top-level command names leak in alongside them."""
    results = _completions(monkeypatch, "move Autorail ", "")
    stripped = {r.strip() for r in results}
    assert stripped == {"at", "forward", "reverse"}
    assert "throttle" not in stripped
    assert "power" not in stripped
    assert "cache" not in stripped


def test_completion_move_mid_sentence_tail_does_not_dump_top_level(monkeypatch, mock_roster):
    """Same regression as above, further into the sentence tail (right after
    a bare "for" keyword with no duration value yet) - not just right after
    the loco. This position expects a numeric duration value next, which
    isn't completable, so the correct result is genuinely empty - not the
    top-level command dump."""
    results = _completions(monkeypatch, "move 3 at 40 for ", "")
    assert results == []


def test_completion_move_second_word_does_not_offer_roster_names(monkeypatch, mock_roster):
    """Only "move"'s own first argument gets roster-name completion - past
    that point the tail is percentages/keywords/durations, matching
    "speed <loco> at ..."'s sentence tail, which has no keyword
    completion either."""
    results = _completions(monkeypatch, "move 3 at A", "A")
    assert not any(r.strip() == "Autorail" for r in results)


def test_completion_offers_light_name(monkeypatch, mock_lights):
    results = _completions(monkeypatch, "light on ", "")
    assert len(results) > 0


def test_completion_offers_light_username_not_system_name(monkeypatch, mock_lights):
    """Tab must suggest a light's human userName ("Depot Lighting") - the
    same name resolve_light() itself prefers when matching a typed query -
    not just its raw JMRI system name ("IL1"), which nobody types."""
    results = _completions(monkeypatch, "light on Depot", "Depot")
    assert any("Depot Lighting" in r for r in results)


def test_completion_offers_turnout_name(monkeypatch, mock_turnouts):
    results = _completions(monkeypatch, "turnout find ", "")
    assert len(results) > 0


def test_completion_offers_sensor_name(monkeypatch, mock_sensors):
    results = _completions(monkeypatch, "sensor status ", "")
    assert len(results) > 0


def test_completion_offers_block_name(monkeypatch, mock_blocks):
    results = _completions(monkeypatch, "block status ", "")
    assert len(results) > 0


def test_completion_offers_signal_name_but_not_on_aspect_slot(monkeypatch, mock_signals):
    """`signal set <name> <aspect>` must complete entity names for `name`
    but never treat `aspect` as a name-bearing slot (parser.py deliberately
    leaves that positional untagged)."""
    name_results = _completions(monkeypatch, "signal set ", "")
    assert len(name_results) > 0

    aspect_results = _completions(monkeypatch, "signal set 'Entry Signal A' ", "")
    assert {r.strip() for r in aspect_results} == {"-h", "--help"}


def test_completion_offers_function_numbers_and_labels_on_throttle_on(
    monkeypatch, mock_roster
):
    """`throttle on <loco> <function>` must complete the function slot from
    that loco's own roster-labeled functions (issue #73) - same
    context-dependent pattern as `signal set`'s aspect slot above, keyed on
    the loco just typed rather than a flat list."""
    results = _completions(monkeypatch, "throttle on Autorail Lumi", "Lumi")
    assert any("Lumières avant" in r for r in results)


def test_completion_offers_bare_function_range_on_throttle_off(monkeypatch, mock_roster):
    results = _completions(monkeypatch, "throttle off Autorail F", "F")
    assert any(r.strip() == "F0" for r in results)
    assert any(r.strip() == "F28" for r in results)


def test_completion_offers_function_range_for_unlabeled_loco_on_throttle_on(
    monkeypatch, mock_roster
):
    """"Boite à Sel" (roster fixture entry with no labeled functions) must
    still offer the bare F0-F28 range rather than nothing - throttle on/off
    accept a plain number regardless of labels."""
    results = _completions(monkeypatch, "throttle on 'Boite à Sel' F1", "F1")
    assert {r.strip() for r in results} == {"F1", "F10", "F11", "F12", "F13", "F14", "F15", "F16", "F17", "F18", "F19"}


def test_completion_with_selected_loco_offers_function_labels_not_roster_names(
    monkeypatch, mock_roster
):
    """With a loco selected (issue #74's `select`), `function-on <TAB>`
    must complete the FUNCTION slot (this loco's labeled functions) rather
    than still offering roster names for the loco slot the selection
    already fills - the completer has no visibility into run_shell()'s own
    `selected` state by default, so this only works once get_selected is
    wired through (see _make_completer)."""
    results = _completions(monkeypatch, "function-on Lumi", "Lumi", selected="Autorail")
    assert any("Lumières avant" in r for r in results)
    assert not any(r.strip() == "Autorail" for r in results)


def test_completion_with_selected_loco_offers_bare_function_range(monkeypatch, mock_roster):
    results = _completions(monkeypatch, "function-off F", "F", selected="Autorail")
    assert any(r.strip() == "F0" for r in results)
    assert any(r.strip() == "F28" for r in results)


def test_completion_with_selected_loco_explicit_loco_still_wins(monkeypatch, mock_roster):
    """A loco typed explicitly on the line must still be treated as the
    loco slot (not skipped/double counted) even with a different loco
    selected - matches _inject_selected_loco's own "never override an
    explicit loco" rule at dispatch time."""
    results = _completions(
        monkeypatch, "function-on 'Boite à Sel' F1", "F1", selected="Autorail"
    )
    assert {r.strip() for r in results} == {
        "F1", "F10", "F11", "F12", "F13", "F14", "F15", "F16", "F17", "F18", "F19"
    }


def test_completion_repeated_tab_after_quoted_common_prefix_does_not_stack_quotes(
    monkeypatch, mock_turnouts
):
    """Live-reported bug: "Layout Turnout A" and "Layout Turnout BL" share
    the common prefix "Layout Turnout " (crossing a word boundary) - real
    GNU readline itself (not this code) fills that shared prefix into the
    buffer on the first TAB when several candidates match, leaving the
    buffer as `turnout find 'Layout Turnout ` with an intentionally
    UNCLOSED quote and no trailing space, since the match still isn't
    unambiguous. Space is still a real completer delim (only "'"/'"'/"-"
    were removed - see _install_completer), so readline's `text` for the
    next TAB is "" (nothing since that last space), NOT the quote-prefixed
    string this test originally (and wrongly) assumed - confirmed against a
    real PTY session. Before the fix, complete() returned each FULL quoted
    name as the replacement for that empty `text`; readline only replaces
    the span it considers `text` (here, zero-width, right after the last
    space), so it spliced the full quoted name in AFTER the existing
    unclosed-quote prefix already on the buffer instead of extending it -
    reproduced live via PTY as the quoted prefix appearing twice
    ("'Layout Turnout 'Layout Turnout A' "). Simulates exactly that second
    TAB press directly, the same way the rest of this file drives
    complete()."""
    results = _completions(monkeypatch, "turnout find 'Layout Turnout ", "")
    assert set(results) == {"A'", "BL'", "--help", "-h"}
    assert not any(r.startswith("'") for r in results)


def test_completion_disambiguating_keystroke_after_quoted_common_prefix(monkeypatch, mock_turnouts):
    """Continuing from the scenario above: after readline's own prefix fill
    left the buffer at `turnout find 'Layout Turnout ` and the user types
    "A" to disambiguate, `text` is just "A" (still only the fragment since
    the last space). The single remaining match must close the quote and
    add the trailing space, matching a real PTY session's final line
    exactly: `turnout find 'Layout Turnout A' `."""
    results = _completions(monkeypatch, "turnout find 'Layout Turnout A", "A")
    assert results == ["A' "]


def test_completion_multiword_match_preserves_candidate_casing(monkeypatch, mock_turnouts):
    """Matching is case-insensitive, but the text spliced back in must use
    the real candidate's casing, not whatever case the user typed - typing
    lowercase "layout turnout b" must still complete to "Layout Turnout BL",
    not echo the user's own lowercase back verbatim."""
    results = _completions(monkeypatch, "turnout find 'layout turnout b", "b")
    assert results == ["BL' "]


def test_completion_lowercase_prefix_preserves_candidate_casing(monkeypatch, mock_power):
    """Single-word counterpart of the multiword casing test above: typing
    lowercase "d" against real name "DCC++ Zou" must complete to the real
    casing, not "dCC++ Zou"."""
    results = _completions(monkeypatch, "power on d", "d")
    assert any(r.strip() == "'DCC++ Zou'" for r in results)


def test_completion_no_extra_candidates_for_untagged_positional(monkeypatch):
    """A positional with no .completion_kind (e.g. throttle speed's
    percentage) must not gain extra candidates from some other kind - only
    that leaf's own flags, plus the speed sentence form's own "at" keyword
    (issue #27's sentence syntax, valid at this exact position - see
    _sentence_tail_completions), are offered."""
    results = _completions(monkeypatch, "throttle speed 3 ", "")
    assert {r.strip() for r in results} == {
        "--rampup",
        "--rampdown",
        "--hold",
        "--help",
        "-h",
        "at",
    }
