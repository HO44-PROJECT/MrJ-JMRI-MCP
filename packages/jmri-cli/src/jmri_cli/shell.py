"""Interactive shell launched by bare `jmri-cli` (no arguments at all).

Owns a single long-lived JmriWsClient for the whole session, so a nonzero
speed genuinely keeps a locomotive moving between commands — unlike
one-shot `jmri-cli throttle ...` invocations, which release every throttle
the instant their own connection closes (see throttle.py's module
docstring for the full explanation and the `client=` kwarg pattern every
WS-based throttle_* function supports for exactly this reason).

Reuses build_parser() and the existing command functions rather than
duplicating argparse or dispatch logic. `;` is just a way to type several
lines at once: a line containing `;` is split into segments and queued, one
per remaining loop iteration, so "throttle on 4; release 4" runs exactly as
if "throttle on 4" and "release 4" had been typed and entered separately —
same one-command-at-a-time dispatch, same timing, no special-cased inner
loop. Each command is split with shlex, parsed with the same parser as
one-shot mode, and its `func` is called with this shell's shared client if
that function accepts a `client` keyword (checked via inspect.signature,
which understands functools.partial natively — no manual unwrapping
needed for the forward/reverse leaves). An exit word (bye/exit/quit) as
one of the `;`-separated segments exits the shell immediately and drops
any remaining queued segments, same as typing it alone.

Exiting the shell (bye/exit/quit/Ctrl-D/Ctrl-C, after the stop-moving-
locos prompt) always releases every throttle this connection still holds
before closing it — see _release_held_throttles — so lights/functions
left on are turned off safely first, not just dropped via the implicit
release JMRI does on disconnect (issue #59, verified live: that implicit
path skips the turn-off-then-settle-delay sequence and can flip a
locomotive's direction).

`throttle sniff` is rejected here: it needs its own connection and its own
indefinite Ctrl-C loop, which would otherwise block this shell's own
input() loop. It still works fine as a one-shot command in a second
terminal.

`help`/`-h`/`--help` typed bare at the prompt print the same front page as
`jmri-cli -h` (banner + command list). This has to be handled explicitly
before parsing: the shell has no top-level positional to dispatch a bare
word on the way one-shot mode's argparse tree does, so without this,
argparse would reject "help" as an invalid choice for the {power,status,...}
subparsers instead of treating it as a request for help. A bare "help"
appearing anywhere else in a typed line (e.g. "throttle help", "throttle
speed help") is rewritten to "-h" before parsing for the same reason -
argparse itself only recognizes "-h"/"--help", never the word "help", so
without this rewrite a mid-line "help" hits the exact same "invalid choice"
error one level down instead of showing that subcommand's help text.

Up/down arrow command history is provided by the stdlib `readline` module:
merely importing it patches input() (used by asyncio.to_thread below) to
support line editing and history navigation, no extra wiring needed for the
arrow keys themselves. History is persisted across sessions to
~/.jmri-cli/shell_history (same directory convention as state.py's
throttle-state cache) so a previous session's commands are still reachable
on the next launch. Import is wrapped in a try/except: readline is in the
stdlib on macOS/Linux but not universally available (notably absent by
default on some Windows Python builds) - falling back to plain input()
without history there is preferable to crashing the whole CLI.

TAB completion is wired the same way (_install_completer, guarded by the
same `readline is None` check): the completer walks build_parser()'s own
argparse subparser tree (_leaf_names/_subparsers_action) rather than a
hand-maintained word list, so it can never drift out of sync with the
real command set. It re-parses the in-progress line with shlex on every
keypress to find which node of that tree the cursor is under, then
offers that node's own subcommand names - or, once the word being typed
starts with "-", that node's own --flags (_option_strings), e.g.
--rampup/--rampdown/--hold on `throttle speed`. A positional token
already typed (a loco address, a percentage) doesn't advance the
tree-walk past a leaf the way a subcommand name does, so a node's flags
stay completable no matter how many positional values precede them on
the line. Two readline quirks needed explicit handling, found by testing
against a real pseudo-terminal rather than trusting the docs: readline's
default word-delimiter set includes "-", which splits "--rampup" into a
bare word after the dashes and breaks flag matching, so
_install_completer strips "-" from `completer_delims`; and readline does
not reliably auto-append a trailing space after completing to a sole
unambiguous match, so complete() appends one itself whenever exactly one
candidate remains - otherwise the next character typed lands glued to
the tail of the just-completed word (confirmed live: "throttle spe"+TAB
produced "throttle speed3" instead of "throttle speed 3" without this).

Once the tree-walk lands on a leaf (e.g. `power on`, `throttle speed`),
the word being typed can also be a positional value rather than a flag -
a system name, a locomotive name, a light/turnout/sensor/signal/block
name. parser.py tags each such positional's own `Action` object with a
plain `.completion_kind = "<kind>"` string attribute (e.g. "system",
"roster") when it's built; `_positional_completion_kind` figures out
which positional slot the cursor is currently on (by counting how many
non-flag tokens have already been typed under this leaf) and looks up
that slot's `Action` to read the tag off it, if any. completion.py's
`_names_for(kind)` then supplies the real candidate names, fetched live
from JMRI and cached - see that module's docstring for why a synchronous
cached lookup is required here (a readline completer must be a plain,
fast, non-raising callable). A positional with no `.completion_kind`
(e.g. a percentage) simply contributes nothing. One kind,
"signal_aspect" (`signal set`'s aspect positional), is context-dependent
instead - see completion.py's `_names_for_signal_aspect` and the
special-case branch below. "function" (`throttle on`/`off`'s function
positional) is a second context-dependent kind, resolved the same way -
see completion.py's `_names_for_function`.
"""

import argparse
import asyncio
import contextlib
import shlex
import sys

try:
    import readline
except ImportError:
    readline = None

from jmri_core import i18n
from jmri_core.constants.cli import SHELL_EXIT_RAMPDOWN_DEFAULT_SECONDS
from jmri_core.jmri_client import get_roster, resolve_roster_entry
from jmri_core.jmri_ws import JmriError, JmriWsClient
from jmri_core.jmri_ws.ramp import ramp_speed

from jmri_cli import completion
from jmri_cli._common import (
    HISTORY_FILE,
    HISTORY_MAX_LINES,
    background_holds,
    cli_throttle_id,
    is_ws_func,
)
from jmri_cli.banner import banner
from jmri_cli.parser import build_parser
from jmri_cli.throttle import _release_one, throttle_direction, throttle_speed

_PROMPT = "jmri-cli> "
_EXIT_WORDS = {"exit", "quit"}
_HELP_WORDS = {"help", "-h", "--help"}


def _load_history() -> None:
    """Load persisted command history into readline, if available."""
    if readline is None:
        return
    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        readline.read_history_file(HISTORY_FILE)


def _save_history() -> None:
    """Persist command history for the next session, if readline is available."""
    if readline is None:
        return
    readline.set_history_length(HISTORY_MAX_LINES)
    with contextlib.suppress(OSError):
        readline.write_history_file(HISTORY_FILE)


_GROUP_NAMES = [
    "cache",
    "light",
    "power",
    "roster",
    "sensor",
    "session-end",
    "session-start",
    "signal",
    "status",
    "throttle",
    "turnout",
]
_SHORTCUT_NAMES = [
    "acquire",
    "release",
    "speed",
    "move",
    "select",
    "clear",
    "stop",
    "estop",
    "forward",
    "reverse",
    "engine-start",
    "engine-stop",
    "function-on",
    "function-off",
]


def _subparsers_action(parser) -> argparse._SubParsersAction | None:
    """The `_SubParsersAction` directly below `parser`, or None if it's a leaf."""
    for action in parser._subparsers._group_actions if parser._subparsers else []:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _leaf_names(parser) -> list[str]:
    """Every subcommand name one level below `parser`, or [] if it has none.

    Walks argparse's own `_SubParsersAction.choices` rather than a
    hand-maintained list, so completion never drifts from parser.py's
    actual command tree (unlike _GROUP_NAMES/_SHORTCUT_NAMES above, which
    only cover the front page and are fine to hand-maintain since they're
    also just decorative help text).
    """
    action = _subparsers_action(parser)
    return sorted(action.choices.keys()) if action else []


def _option_strings(parser) -> list[str]:
    """Every `--flag`/`-f` string this parser node accepts (e.g. `--rampup`,
    `-h`), read from argparse's own optionals group - same rationale as
    _leaf_names: derived from the real tree, not a hand-maintained list, so
    a leaf's flags (throttle speed's --rampup/--rampdown/--hold, etc.) are
    completable without this file needing to know they exist.
    """
    names = []
    for action in parser._optionals._group_actions:
        names.extend(action.option_strings)
    return sorted(names)


def _positionals(parser) -> list[argparse.Action]:
    """Every positional Action directly on `parser` (skipping the
    subparsers action itself, which _subparsers_action already handles
    separately) - in declaration order, matching how argparse consumes
    them off the command line.
    """
    return [
        action
        for action in parser._get_positional_actions()
        if not isinstance(action, argparse._SubParsersAction)
    ]


def _positional_completion_kind(node, consumed_count: int) -> str | None:
    """The `.completion_kind` tag (see parser.py) of the positional Action
    at slot `consumed_count` under leaf `node`, or None if that slot has
    no positionals left / isn't tagged (e.g. a percentage). `signal set`'s
    second positional, the aspect, is tagged "signal_aspect", and `throttle
    on`/`off`'s second positional, the function, is tagged "function" -
    both context-dependent kinds resolved specially in `_make_completer`
    below, not via `completion._names_for` like every other kind.
    """
    positionals = _positionals(node)
    if consumed_count >= len(positionals):
        return None
    return getattr(positionals[consumed_count], "completion_kind", None)


def _make_completer(parser, get_selected=lambda: None):
    """Build a readline completer function closed over `parser`.

    Re-parses the in-progress line (via shlex, same as the real dispatch
    path) on every TAB press to find which subparser node the cursor is
    currently under, then offers that node's own subcommand names and
    `--flags` (or, at the top level, the group/shortcut names plus
    exit/help words) as completions for the word being typed. Unlike
    run_shell()'s own argv rewrite, an unparseable partial line (unbalanced
    quotes, still being typed) falls back to no completions rather than
    erroring — TAB is pressed mid-edit far more often than a line is
    actually ready.

    `get_selected`: called on every TAB press to read run_shell()'s current
    `selected` loco (name, or None) — a zero-arg callable rather than a
    plain value since this completer is installed once up front (before
    `select`/`clear` can even run) while the selection changes throughout
    the session; a callable is the only way this closure can see a value
    that doesn't exist yet at install time and keeps changing after.
    """
    # "move"/"select"/"clear" are shell-only sentence forms (issues #27,
    # #74), not real argparse leaves, so _leaf_names(parser) doesn't see
    # them - added explicitly so they complete at the top level like the
    # other shortcuts do.
    top_level = {*_leaf_names(parser), "move", "select", "clear", *_EXIT_WORDS, *_HELP_WORDS}

    def complete(text: str, state: int) -> str | None:
        buffer = readline.get_line_buffer()[: readline.get_endidx()]
        unterminated_quote = False
        try:
            tokens = shlex.split(buffer)
        except ValueError:
            # An in-progress multi-word name that GNU readline itself has
            # partially filled in (its own longest-common-prefix behavior
            # when several candidates share a prefix, e.g. two names both
            # starting "Layout Turnout ") leaves an intentionally unclosed
            # quote in the buffer - normal mid-edit state, not a bad line.
            # Appending the matching close quote lets shlex still see it as
            # ONE token for the tree-walk below; falling back to a bare
            # .split() instead (the previous behavior) split it into
            # several, over-counting positionals_consumed and knocking the
            # tree-walk off the leaf whose positional was actually being
            # typed - live-reported as completion silently offering only
            # --flags after the first TAB of a multi-candidate quoted name.
            tokens = None
            for quote_char in ("'", '"'):
                if buffer.count(quote_char) % 2:
                    with contextlib.suppress(ValueError):
                        tokens = shlex.split(buffer + quote_char)
                        unterminated_quote = True
                    break
            if tokens is None:
                tokens = buffer.split()
        # If the buffer doesn't end in whitespace, the last token is the
        # word being completed, not yet a completed command component. An
        # unterminated quote forces the same conclusion regardless of
        # trailing whitespace: the space(s) after "Layout Turnout" above are
        # themselves still INSIDE the quoted word being typed, not a real
        # separator marking that word as finished.
        still_typing_last_token = unterminated_quote or not (
            buffer.endswith((" ", "\t")) or not tokens
        )
        typed_tokens = tokens[:-1] if still_typing_last_token else tokens
        # The value typed so far for the word currently being completed,
        # shlex-unquoted - e.g. "Layout Turnout A", not just "A". Needed
        # because GNU readline's own `text` argument is only the fragment
        # since the last space (a real delimiter, unlike "-"/quotes above),
        # so for a multi-word name it only ever holds the last word typed,
        # not everything since the value started. Matching candidates
        # against `text` alone would make "Layout Turnout A" un-completable
        # past its first word - "A" doesn't prefix-match "Layout Turnout A".
        in_progress_value = tokens[-1] if still_typing_last_token and tokens else ""

        node = parser
        # Counts non-flag tokens seen after the tree-walk has already
        # reached a true leaf (no further subparser to descend into) -
        # this is how many of that leaf's own positionals (loco, system,
        # light name, ...) are already typed, so the next one can be
        # identified and completed by kind.
        positionals_consumed = 0
        for token in typed_tokens:
            # Only positional subcommand tokens walk the tree - a --flag
            # (or a value consumed by one) mid-line doesn't change which
            # node the cursor is under.
            if token.startswith("-"):
                continue
            action = _subparsers_action(node)
            if action is None:
                # Already at a leaf: this and every remaining non-flag
                # token is one of the leaf's own positional values, not a
                # subcommand name - keep counting instead of stopping at
                # the first one.
                positionals_consumed += 1
                continue
            if token not in action.choices:
                break
            node = action.choices[token]

        # A selected loco (issue #74's `select`) implicitly fills a leaf's
        # first "roster"-tagged positional the same way _inject_selected_loco
        # splices it into argv at dispatch time - completion needs the same
        # reasoning so the NEXT slot (e.g. `function-on`'s function argument)
        # completes correctly instead of still offering loco names for a
        # slot the user no longer has to type. Mirrors
        # _inject_selected_loco's own given-vs-absorbable disambiguation
        # (see its docstring): only bumps past the roster slot when every
        # token typed so far - PLUS the one currently being completed,
        # which _inject_selected_loco never has to account for since it
        # only ever runs on a finished line - can be fully explained by the
        # leaf's OTHER positionals, i.e. the roster slot is still genuinely
        # empty. Without the +1, a fully-explicit "function-on 'Boite à
        # Sel' F1<TAB>" would look identical to the 1-token ambiguous case
        # while F1 is still being typed, wrongly bumping past a loco that
        # WAS typed.
        selected_loco = get_selected() if node is not parser else None
        loco_slot_filled_by_selection = False
        if selected_loco is not None:
            leaf_positionals = _positionals(node)
            given_count = positionals_consumed + (1 if still_typing_last_token else 0)
            other_max_absorbable = len(leaf_positionals) - 1
            if (
                leaf_positionals
                and getattr(leaf_positionals[0], "completion_kind", None) == "roster"
                and given_count <= other_max_absorbable
            ):
                positionals_consumed += 1
                loco_slot_filled_by_selection = True

        # "'"/'"' are pulled out of completer_delims by _install_completer
        # (see there for why), so once this completer has inserted a quote,
        # readline's own `text` for the NEXT TAB includes that leading quote
        # too - it's now just an ordinary word character as far as
        # readline's word-boundary logic is concerned. Only relevant to
        # flag/subcommand candidates below (never quoted, so a leading quote
        # in `text` there could never legitimately match anything);
        # entity-name candidates are matched against in_progress_value
        # instead, which is already shlex-unquoted.
        flag_text = text[1:] if text[:1] in ("'", '"') else text

        entity_matches: list[str] = []
        if node is parser and typed_tokens == ["select"]:
            # "select" is a shell-only sentence form (issue #74), never a
            # real argparse leaf, so the tree-walk above can't advance past
            # `parser` for it the way it does for e.g. "throttle on" - its
            # own loco argument would otherwise fall into the plain
            # top_level branch below (command names, not roster names).
            # Special-cased here the same way signal_aspect/function are
            # below, just one level up since select has no leaf node at all.
            candidates = set()
            value_lower = in_progress_value.lower()
            entity_matches = sorted(
                name
                for name in completion._names_for("roster")
                if name.lower().startswith(value_lower)
            )
        elif node is parser and typed_tokens[:1] == ["move"]:
            # "move" is a shell-only sentence form (issue #27), like
            # "select" above never a real argparse leaf, so the tree-walk
            # above can never advance `node` past `parser` for it - EVERY
            # word of a "move" line, not just its first, is seen with
            # `node is parser`. Without this branch, any word past the
            # first (the percentage, "at", "for 5s", ...) fell through to
            # the plain `node is parser` branch below and offered the full
            # top-level command list instead - live-reported as "TAB after
            # `move Autorail ` dumps every command name", i.e. "completion
            # doesn't work for move at all".
            #
            # "move"'s own grammar: <loco> [forward|reverse] [at] <pct>
            # [for D] [up D] [down D] (see _parse_move_sentence). The loco
            # slot (word 1, or implicitly filled by a `select`ed loco) gets
            # roster-name matches, same as before. Every word after that is
            # a keyword/percentage/duration - percentages/durations aren't
            # completable (they're free-form numbers), but the KEYWORDS
            # themselves now are, via _sentence_tail_completions, rather
            # than being silently unsupported the way this branch's first
            # version left them (reported live as "why doesn't move
            # complete its own syntax like everything else").
            candidates = set()
            loco_given = typed_tokens != ["move"] or get_selected() is not None
            if not loco_given:
                value_lower = in_progress_value.lower()
                entity_matches = sorted(
                    name
                    for name in completion._names_for("roster")
                    if name.lower().startswith(value_lower)
                )
            else:
                # tail = everything after "move" and the loco token, minus
                # the loco token itself when it was actually typed (not
                # implicitly filled by selection - that token never
                # appears in typed_tokens at all).
                loco_typed = typed_tokens != ["move"]
                tail = typed_tokens[2:] if loco_typed else typed_tokens[1:]
                candidates = _sentence_tail_completions(tail, leading_direction=True)
        elif node is parser:
            candidates = top_level
        elif flag_text.startswith("-"):
            candidates = _option_strings(node)
        else:
            # A leaf's subcommand names (usually none - _leaf_names is []
            # for a true leaf) plus its own flags: an empty/non-dash text
            # at a leaf still needs its --flags offered (e.g. "speed 3 40"
            # then bare TAB), not just once the user has already typed "-".
            candidates = {*_leaf_names(node), *_option_strings(node)}
            if (
                (typed_tokens[:1] == ["speed"] or typed_tokens[:2] == ["throttle", "speed"])
                and positionals_consumed >= 1
            ):
                # `speed`'s sentence form (issue #27) is a friendlier
                # alternative to its own --hold/--rampup/--rampdown flags
                # (already in `candidates` above via _option_strings) but,
                # unlike them, was never completable at all - the flags'
                # presence made this leaf look fully covered, but "at"/
                # "for"/"up"/"down"/"forward"/"reverse" are equally valid
                # syntax here and got no completion support whatsoever
                # (reported live for "move", which has no argparse leaf to
                # hide behind - this leaf-level gap is the same bug for
                # "speed"). `positionals_consumed >= 1` (not 2): the pct
                # positional itself only reports .completion_kind None (no
                # entity list), so this still needs to fire once the loco
                # alone is given/selected, to offer "at" pre-pct too - see
                # _sentence_tail_completions leading_direction=False, which
                # models the pct slot itself the same way regardless. The
                # loco's own token is excluded from `tail` - when it was
                # implicitly filled by selection (loco_slot_filled_by_selection)
                # it never appeared in typed_tokens to begin with, so only
                # positionals_consumed - 1 of the leaf's OWN typed tokens
                # are the tail; when typed explicitly, the same slice just
                # drops that one token too.
                own_typed = typed_tokens[-positionals_consumed:] if positionals_consumed else []
                tail = own_typed if loco_slot_filled_by_selection else own_typed[1:]
                candidates |= _sentence_tail_completions(tail, leading_direction=False)
            kind = _positional_completion_kind(node, positionals_consumed)
            if kind is not None:
                # Matched against in_progress_value (the whole value typed
                # so far for this positional, already shlex-unquoted - see
                # above) rather than text/flag_text: readline's own `text`
                # is only the fragment since the last space, which would
                # make a multi-word name uncompletable past its first word
                # ("A" alone doesn't prefix-match "Layout Turnout A").
                value_lower = in_progress_value.lower()
                if kind in ("signal_aspect", "function"):
                    # Unlike every other kind (a flat, context-free list),
                    # valid aspects/functions depend on which mast/loco was
                    # already typed as this leaf's OWN positional 0 - not
                    # looked up by _names_for, which has no notion of "the
                    # value typed for a different positional on this same
                    # line". When that positional was never actually typed
                    # but implicitly filled by a `select`ed loco instead
                    # (see above), its value never appeared in typed_tokens
                    # at all - use the selection directly rather than
                    # indexing into typed_tokens, which would grab the
                    # wrong token (or go out of range).
                    if loco_slot_filled_by_selection and positionals_consumed == 1:
                        prior_value = selected_loco
                    else:
                        prior_value = (
                            typed_tokens[-positionals_consumed] if positionals_consumed >= 1 else ""
                        )
                    if kind == "signal_aspect":
                        names = completion._names_for_signal_aspect(prior_value)
                    else:
                        names = completion._names_for_function(prior_value)
                else:
                    names = completion._names_for(kind)
                entity_matches = sorted(
                    name for name in names if name.lower().startswith(value_lower)
                )
        flag_text_lower = flag_text.lower()
        flag_matches = sorted(
            name for name in candidates if name.lower().startswith(flag_text_lower)
        )
        # readline only ever replaces the span it considers `text` (from
        # begidx to endidx) with whatever this function returns - it does
        # NOT re-splice a full replacement value starting earlier in the
        # buffer. flag/subcommand words never contain spaces, so `text`
        # already covers everything typed of them and returning the bare
        # name (matched above) is correct as-is. A multi-word entity name
        # is different: in_progress_value (matched against, above) can
        # span several of readline's own "words" (space is still a real
        # delimiter - only quotes/"-" were removed from completer_delims),
        # so `text` only covers its LAST word. Blindly returning the full
        # quoted name here would make readline splice it in starting at
        # `text`'s own start position, duplicating everything already typed
        # before it (live-reproduced via a real PTY: buffer ended up as
        # "'Layout Turnout 'Layout Turnout A' ", the quoted prefix appearing
        # twice). The fix: return only the replacement for `text`'s own
        # span (the last len(text) chars of in_progress_value, corrected to
        # the candidate's real casing since matching is case-insensitive)
        # plus whatever of the name still follows in_progress_value - never
        # the literal `text` echoed back verbatim, which would freeze in
        # whatever case the user happened to type (e.g. completing "d" -> a
        # candidate "DCC++ Zou" must come back "DCC++ Zou", not "dCC++
        # Zou").
        entity_completions = []
        for name in entity_matches:
            already_typed = name[: len(in_progress_value)][len(in_progress_value) - len(text) :]
            tail = name[len(in_progress_value) :]
            if unterminated_quote:
                # An opening quote for this value already sits earlier in
                # the buffer (ours from a previous completion, or
                # readline's own longest-common-prefix fill) - never add
                # another, just close it.
                entity_completions.append(already_typed + tail + "'")
            elif shlex.quote(name) == name:
                # No shell-special characters (e.g. "Autorail", "Parc") -
                # quoting would be needless noise the existing test suite
                # explicitly checks for (bare word, no surrounding quotes).
                entity_completions.append(already_typed + tail)
            else:
                entity_completions.append("'" + already_typed + tail + "'")
        matches = entity_completions + flag_matches
        # GNU readline doesn't reliably auto-append a trailing space after
        # an unambiguous single-match completion (observed empirically,
        # not just in theory - readline_delims tweaks alone don't fix it),
        # so this appends one explicitly: with exactly one candidate, the
        # word is done and the cursor should land ready for the next
        # token, not glued to the tail of the one just completed.
        if len(matches) == 1:
            return matches[0] + " " if state == 0 else None
        return matches[state] if state < len(matches) else None

    return complete


def _install_completer(parser, get_selected=lambda: None) -> None:
    """Enable TAB completion at the shell prompt, if readline is available."""
    if readline is None:
        return
    readline.set_completer(_make_completer(parser, get_selected))
    # readline's default completer_delims treats "-" as a word boundary,
    # which splits "--rampup" into a bare word after the dashes - this is
    # what silently broke both flag matching and the trailing space
    # readline normally appends after an unambiguous completion. Dropping
    # "-" (leaving the rest of the defaults untouched) makes "--rampup" one
    # complete word, matching how it's actually typed and how the rest of
    # this completer already reasons about it via shlex tokens.
    #
    # Quotes ("'" and '"') are dropped for the same kind of reason, found by
    # live testing: a multi-word JMRI name ("Quai des Fleurs") gets quoted
    # by complete() below so it round-trips through shlex, but with the
    # default delims readline treats the quote character itself as a word
    # boundary - so once a completion has inserted an opening quote (either
    # readline's own longest-common-prefix fill for several candidates, or
    # this completer's own quoted match), the NEXT TAB press sees `text`
    # starting fresh right after that quote, with no memory that a quote
    # came before it. That silently reproduced the parser.py-level bug this
    # module already works around for "-": here it showed up as runs of
    # doubled/tripled leading quotes on repeated TABs against a name typed
    # incrementally (reported live: "light on Q<TAB><TAB>" against a
    # multi-candidate prefix like "Quai ..." ended up as "light on ''Quai").
    # Removing quotes from completer_delims makes a quoted word one token to
    # readline too, matching how the rest of this completer already reasons
    # about it - complete() strips/reapplies the leading quote itself (see
    # flag_text there) since `text` then legitimately includes it.
    delims = readline.get_completer_delims().replace("-", "").replace("'", "").replace('"', "")
    readline.set_completer_delims(delims)
    readline.parse_and_bind("tab: complete")


def _command_list() -> str:
    """Render the top-level command list, shell-flavored (no `jmri-cli` prefix)."""
    group_help = {name: i18n.t(f"help.group.{name}") for name in _GROUP_NAMES}
    shortcut_help = {name: i18n.t(f"help.shortcut.{name}") for name in _SHORTCUT_NAMES}
    width = max(len(name) for name in {**group_help, **shortcut_help})
    lines = [i18n.t("cli.commands_header")]
    lines += [f"  {name:<{width}}  {help_text}" for name, help_text in group_help.items()]
    lines.append("")
    lines.append(i18n.t("cli.shortcuts_header"))
    lines += [f"  {name:<{width}}  {help_text}" for name, help_text in shortcut_help.items()]
    lines.append("")
    lines.append(i18n.t("cli.help_hint_shell_group"))
    lines.append(i18n.t("cli.help_hint_shell_example"))
    return "\n".join(lines)


async def _read_line() -> str | None:
    """Read one line from the prompt, or None on EOF (Ctrl-D)."""
    try:
        return await asyncio.to_thread(input, _PROMPT)
    except EOFError:
        return None


def _moving_addresses(client: JmriWsClient) -> list[int]:
    """DCC addresses this shell's connection holds with a nonzero speed."""
    addresses = []
    for throttle_id, state in client.all_throttle_states().items():
        speed = state.get("speed") or 0.0
        if speed != 0.0:
            addresses.append(state.get("address", throttle_id))
    return sorted(addresses)


async def _cancel_pending_holds() -> None:
    """Cancel every background `--hold` task still pending and wait for
    each to unwind, so nothing keeps driving a throttle after the shell
    has decided to stop it (or is about to close the connection outright).

    Cancelling before `_confirm_exit`'s own ramp-down avoids racing two
    separate speed-changing sequences against the same throttle; awaiting
    with return_exceptions=True absorbs the CancelledError each task
    raises on its way out (see _background_hold in throttle.py, which
    ramps back to 0 on cancellation same as a Ctrl-C mid-hold) without
    letting one task's cancellation stop the others from being awaited.
    """
    pending = [t for t in background_holds.values() if not t.done()]
    if not pending:
        return
    # Give every task at least one scheduler tick before cancelling: a task
    # cancelled before its coroutine ever starts raises CancelledError at
    # the task boundary without running any of its own code, so a hold
    # cancelled the instant it's created would skip execute_speed_change's
    # ramp-to-0-on-cancel step entirely and leave the locomotive at speed.
    await asyncio.sleep(0)
    await asyncio.gather(*pending, return_exceptions=True)


async def _confirm_exit(client: JmriWsClient) -> bool:
    """Prompt for confirmation if anything's moving; ramp it down on yes.

    Returns:
        True if the shell should actually exit now, False to keep going
        (only possible if the user is re-prompted and changes their mind —
        currently every path returns True, "no" just skips the ramp-down).
    """
    await _cancel_pending_holds()

    moving = _moving_addresses(client)
    if not moving:
        return True

    addresses = ", ".join(str(a) for a in moving)
    reply = await asyncio.to_thread(
        input,
        i18n.t("cli.shell_stop_prompt", n=len(moving), addrs=addresses),
    )
    if reply.strip().lower() in ("", "y", "yes"):
        for address in moving:
            throttle_id = cli_throttle_id(address)
            state = client.throttle_state(throttle_id) or {}
            current = state.get("speed") or 0.0
            try:
                await ramp_speed(
                    client, throttle_id, current, 0.0, SHELL_EXIT_RAMPDOWN_DEFAULT_SECONDS
                )
            except JmriError as exc:
                print(
                    i18n.t(
                        "cli.throttle_error_stopping_address", address=address, message=str(exc)
                    ),
                    file=sys.stderr,
                )
    else:
        print(i18n.t("cli.shell_exit_no_stop"), file=sys.stderr)
    return True


async def _release_held_throttles(client: JmriWsClient) -> None:
    """Release every address this shell's connection holds, on every exit
    path (bye/exit/quit/Ctrl-D/Ctrl-C).

    JMRI releases a throttle the instant its connection closes regardless
    — but doing that implicitly, via client.close() alone, skips the
    turn-off-every-active-function-then-settle-delay sequence _release_one
    already does for an explicit `release` (issue #59, verified live:
    releasing with a function like lights still active leaves the decoder
    in an unpredictable state, e.g. a flipped direction). Reuses
    _release_one exactly rather than duplicating that sequence, so exiting
    the shell is exactly as safe as typing `release` for every held
    address before leaving.
    """
    addresses = sorted(
        {
            info["address"]
            for info in client.all_throttle_states().values()
            if info.get("address") is not None
        }
    )
    for address in addresses:
        await _release_one(address, client=client)


_DURATION_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0}
_SENTENCE_KEYWORDS = {"at", "for", "up", "down", "forward", "reverse"}


def _parse_duration(token: str) -> float:
    """Parse a duration token: bare number = seconds, or a `10s`/`5m`/`1h` suffix.

    Matches `throttle speed`'s existing `--hold`/`--rampup`/`--rampdown`
    meaning (a plain float = seconds) - this only adds the optional unit
    suffix on top, it doesn't change what a bare number means.
    """
    if token and token[-1] in _DURATION_UNITS:
        return float(token[:-1]) * _DURATION_UNITS[token[-1]]
    return float(token)


def _sentence_tail_completions(tail_tokens: list[str], *, leading_direction: bool) -> set[str]:
    """Which words could legally come next in a `speed`/`move` sentence
    tail (everything typed after the loco), given `tail_tokens` already
    typed there - either `_SENTENCE_KEYWORDS` members still available, or
    an empty set when the next word must be a number instead (a
    percentage or a duration value), which isn't completable, or when the
    grammar is already exhausted (nothing more can legally follow).

    Walks the same grammar `_parse_speed_sentence`/`_parse_move_sentence`
    parse, one token at a time, rather than re-deriving it separately - so
    completion can never offer something the parser would then reject.
    `leading_direction=True` is `move`'s shape (`[forward|reverse] [at]
    <pct> [for D] [up D] [down D]` - direction, if any, comes first, before
    the pct); `leading_direction=False` is `speed`'s (`[at] <pct> [for D]
    [up D] [down D] [forward|reverse]` - direction, if any, comes last,
    after every duration keyword+value pair, and terminates the sentence:
    nothing can follow it). Each of "for"/"up"/"down"/"forward"/"reverse"
    is usable at most once; "at" only before the pct and only if not
    already given.
    """
    remaining_durations = {"for", "up", "down"}
    direction_available = True
    direction_given = False
    i = 0
    pct_given = False
    at_given = False
    if leading_direction and i < len(tail_tokens) and tail_tokens[i] in ("forward", "reverse"):
        direction_available = False
        direction_given = True
        i += 1
    if i < len(tail_tokens) and tail_tokens[i] == "at":
        at_given = True
        i += 1
    if i < len(tail_tokens):
        # Whatever sits here is the pct value itself (or still being
        # typed) - not a keyword position, consume and move past it.
        pct_given = True
        i += 1
    mid_duration_value = False
    while i < len(tail_tokens):
        token = tail_tokens[i]
        if token in remaining_durations:
            remaining_durations.discard(token)
            # This keyword's own duration value is the next token - if it
            # isn't there yet (this keyword is the LAST token typed so
            # far), the next word to complete is that value, not another
            # keyword.
            mid_duration_value = i + 1 >= len(tail_tokens)
            i += 2
        elif token in ("forward", "reverse"):
            direction_available = False
            direction_given = True
            mid_duration_value = False
            i += 1
        else:
            mid_duration_value = False
            i += 1
    if not pct_given:
        # Next word must be the pct itself (a number) unless "at" is still
        # available as an optional filler before it, or (move only) a
        # direction keyword hasn't been used yet - nothing else is legal
        # here, and none of those three are ever wrong to offer together.
        candidates = set()
        if not at_given:
            candidates.add("at")
        if leading_direction and direction_available:
            candidates.add("forward")
            candidates.add("reverse")
        return candidates
    if mid_duration_value:
        # Sitting right after a bare "for"/"up"/"down" with no value yet -
        # a duration is expected next, not another keyword.
        return set()
    if not leading_direction and direction_given:
        # speed's trailing direction keyword ends the sentence - nothing
        # legally follows it.
        return set()
    candidates = set(remaining_durations)
    if not leading_direction and direction_available:
        candidates.add("forward")
        candidates.add("reverse")
    return candidates


def _parse_speed_sentence(tokens: list[str]) -> argparse.Namespace | None:
    """Parse the shell-only `<loco> [at] <pct> [for D] [up D] [down D] [forward|reverse]`
    tail (loco and percentage already stripped of any leading `speed`/`move`
    verb by the caller) into the same `argparse.Namespace` shape `throttle
    speed`'s own parser leaf produces, so it can be dispatched through the
    exact same throttle_speed() - this is purely a friendlier front-end for
    typing, no new business logic (see parser.py's `speed` leaf for the
    flag-based equivalent: `for`->--hold, `up`->--rampup, `down`->--rampdown).
    `direction`, if present, is returned as a plain string for the caller to
    dispatch separately via throttle_direction() - never turned into a sign
    on speed_percent.

    Returns None if `tokens` doesn't match this shape (missing loco/pct, an
    unrecognized trailing keyword, or a malformed duration) - the caller
    then falls back to the existing argparse-based dispatch, which will
    produce its own, more precise error for a genuinely bad line.

    A `loco` that is itself one of `_SENTENCE_KEYWORDS` (e.g. tokens
    starting `["at", "40", ...]`, the shape left behind when a selected
    loco's token is omitted - see _parse_sentence_with_selection) is
    rejected rather than accepted as a literal loco name: no real roster
    name collides with a keyword, and accepting it here would make the
    omitted-loco case indistinguishable from a nonsense explicit one,
    since a plain syntax check alone can't tell them apart.
    """
    if len(tokens) < 2:
        return None
    loco, *rest = tokens
    if loco in _SENTENCE_KEYWORDS:
        return None
    if rest and rest[0] == "at":
        rest = rest[1:]
    if not rest:
        return None
    pct_token, *rest = rest
    try:
        speed_percent = float(pct_token)
    except ValueError:
        return None

    seconds = rampup = rampdown = None
    direction: str | None = None
    i = 0
    while i < len(rest):
        keyword = rest[i]
        if keyword in ("for", "up", "down"):
            if i + 1 >= len(rest):
                return None
            try:
                duration = _parse_duration(rest[i + 1])
            except ValueError:
                return None
            if keyword == "for":
                seconds = duration
            elif keyword == "up":
                rampup = duration
            else:
                rampdown = duration
            i += 2
        elif keyword in ("forward", "reverse"):
            direction = keyword
            i += 1
        else:
            return None

    return argparse.Namespace(
        loco=loco,
        speed_percent=speed_percent,
        rampup=rampup,
        rampdown=rampdown,
        seconds=seconds,
        direction=direction,
    )


def _parse_move_sentence(tokens: list[str]) -> argparse.Namespace | None:
    """Parse the shell-only `move <loco> [forward|reverse] [at] <pct> [for D]
    [up D] [down D]` sentence form: loco first, then an optional direction
    keyword, then the same `[at] <pct> [for D] [up D] [down D]` tail as
    `_parse_speed_sentence`. Returns the same Namespace shape (with
    `direction` set from the leading keyword instead of a trailing one), or
    None if it doesn't match.
    """
    if len(tokens) < 2:
        return None
    loco, *rest = tokens
    direction: str | None = None
    if rest and rest[0] in ("forward", "reverse"):
        direction = rest[0]
        rest = rest[1:]
    parsed = _parse_speed_sentence([loco, *rest])
    if parsed is None:
        return None
    if direction is not None:
        if parsed.direction is not None and parsed.direction != direction:
            return None
        parsed.direction = direction
    return parsed


def _parse_sentence_with_selection(
    parse_fn, tokens: list[str], selected: str | None
) -> argparse.Namespace | None:
    """Try `parse_fn(tokens)` (loco given explicitly) first; if that fails
    and a loco is `select`ed, retry as `parse_fn([selected, *tokens])` -
    the sentence forms' loco positional (issue #27) predates `select`
    (issue #74) and always expects to see a loco token, so the only way to
    let it be omitted when one is selected is to supply it ourselves and
    let the retry either succeed or fail on its own terms. Never guesses
    which reading is right when both could apply; explicit-loco is always
    tried first so e.g. `move 3 at 40` with a *different* loco selected
    still moves loco 3, not the selection.
    """
    parsed = parse_fn(tokens)
    if parsed is not None or selected is None:
        return parsed
    return parse_fn([selected, *tokens])


async def _dispatch_speed_sentence(ns: argparse.Namespace, client: JmriWsClient) -> None:
    """Run a parsed speed-sentence Namespace through the existing, unmodified
    throttle_direction()/throttle_speed() - purely sequential dispatch, exactly
    as if the user had typed `throttle forward <loco>` (or `reverse`) followed
    by `throttle speed <loco> <pct> ...` as two separate lines. No address/
    prefix resolution, no acquire-to-read-state, no computed sign: `ns.direction`
    is just a second command run first, never folded into speed_percent.
    """
    if ns.direction is not None:
        direction_ns = argparse.Namespace(
            loco=ns.loco,
            rampup=ns.rampup,
            rampdown=ns.rampdown,
            seconds=None,
        )
        await throttle_direction(direction_ns, forward=(ns.direction == "forward"), client=client)
    await throttle_speed(ns, client=client)


def _flag_takes_value(node, flag: str) -> bool:
    """Whether `flag` (e.g. "--hold") consumes the next argv token as its
    value under `node` - true for an ordinary `store`-style option, false
    for a `store_true`/`store_false` switch (e.g. "--lights-only"). Used by
    _count_leaf_positionals_given to skip a flag's value token without
    miscounting it as one of the leaf's own positionals.
    """
    for action in node._optionals._group_actions:
        if flag in action.option_strings:
            return action.nargs != 0
    return False


def _count_leaf_positionals_given(node, leaf_args: list[str]) -> int:
    """How many of `node`'s own positional values are present in
    `leaf_args` (the portion of argv after the subcommand path) - counting
    only genuine positional tokens, not `--flag`/`-f` strings or the value
    token a value-taking flag consumes right after it (e.g. "--hold 0.05"
    contributes 0, not 1 - "0.05" belongs to --hold, not to a positional).
    """
    count = 0
    skip_next = False
    for token in leaf_args:
        if skip_next:
            skip_next = False
            continue
        if token.startswith("-"):
            skip_next = _flag_takes_value(node, token)
            continue
        count += 1
    return count


def _leaf_node_for(parser, argv: list[str]) -> tuple[object, int]:
    """Walk `parser`'s tree the same way `_make_completer` does, returning
    the leaf `argv` resolves to (or the deepest node reached, if `argv`
    doesn't fully resolve) plus how many leading tokens were consumed
    reaching it - used by `_inject_selected_loco` to find where a leaf's
    own positionals start.
    """
    node = parser
    consumed = 0
    for token in argv:
        action = _subparsers_action(node)
        if action is None or token not in action.choices:
            break
        node = action.choices[token]
        consumed += 1
    return node, consumed


def _inject_selected_loco(parser, argv: list[str], selected: str) -> list[str]:
    """Splice `selected` into `argv` as the value for a leaf's first
    "roster"-tagged positional, if that leaf has one and it's about to be
    left empty (issue #74's `select <loco>` shell mode).

    Only ever inserts, never overrides a loco the user did type - e.g.
    `speed Boite 40` (a different loco named explicitly) is untouched.
    Matches by the leaf's own positional count so it doesn't misfire on
    commands with no roster positional at all (`power on`, `cache info`,
    ...) or ones where a roster positional isn't the first (none exist
    today, but this stays generic rather than hardcoding "index 0").

    The roster positional is always mandatory (nargs=None) wherever it
    appears in this parser tree, so a bare token count alone can't tell
    "loco given" from "loco omitted, this token is for the next
    positional" - e.g. `throttle speed 40` is ambiguous between
    loco="40" and an omitted loco with speed_percent="40". Resolved in
    favor of the omitted-loco reading by comparing against how many
    tokens the OTHER (non-roster) positionals could absorb at most: if
    every typed token can be fully explained by those (mandatory or
    optional), the roster slot must still be empty. This is what makes
    `speed 40` with a loco selected mean "speed_percent=40", matching
    issue #74's design of `speed` becoming effectively optional once a
    loco is selected, not just "insert only into a literally empty argv".
    """
    node, consumed = _leaf_node_for(parser, argv)
    positionals = _positionals(node)
    if not positionals or getattr(positionals[0], "completion_kind", None) != "roster":
        return argv
    other_max_absorbable = len(positionals) - 1
    leaf_args = argv[consumed:]
    given_count = _count_leaf_positionals_given(node, leaf_args)
    if given_count > other_max_absorbable:
        return argv
    return [*argv[:consumed], selected, *leaf_args]


async def run_shell() -> None:
    """Run the interactive shell until the user exits.

    Each line is parsed with the same argparse tree as one-shot mode; a
    bad line or `-h`/`--help` triggers argparse's own SystemExit, which is
    caught here so it doesn't kill the session (one-shot mode wants that
    same SystemExit to propagate to the OS exit code — the shell doesn't).

    A `throttle speed`/`forward`/`reverse --hold` runs its ramp/hold/
    auto-stop in the background (see throttle.py's _background_hold) so
    it doesn't block this loop — any such task still pending is cancelled
    and awaited before the connection closes, on every exit path
    (_confirm_exit and this function's own `finally`), so a hold is never
    silently abandoned mid-flight.
    """
    global _PROMPT
    parser = build_parser()
    client = JmriWsClient()
    _load_history()

    pending_lines: list[str] = []
    selected: dict | None = None

    # Declared before _install_completer so the completer's get_selected
    # closure can read `selected`'s current value on every TAB press
    # (issue: `select`ed-loco completion) even though it's reassigned by
    # the "select"/"clear" handling further down - a closure captures the
    # variable itself, not a snapshot, so later reassignment is visible.
    _install_completer(parser, get_selected=lambda: selected["name"] if selected else None)
    print(banner())
    print(i18n.t("cli.shell_welcome"))

    try:
        while True:
            if pending_lines:
                line = pending_lines.pop(0)
            else:
                try:
                    line = await _read_line()
                except KeyboardInterrupt:
                    print()
                    if await _confirm_exit(client):
                        return
                    continue

                if line is None:
                    print()
                    if await _confirm_exit(client):
                        return
                    continue

            # ";" separates multiple commands on one typed line - queue the
            # rest and process just the first now, so each one runs through
            # this same loop exactly as if it had been typed on its own
            # line (same one-command-at-a-time timing/dispatch, no separate
            # inner loop duplicating this logic).
            if ";" in line:
                segments = line.split(";")
                pending_lines[:0] = segments[1:]
                line = segments[0]

            stripped = line.strip()
            if not stripped:
                continue

            if stripped in _EXIT_WORDS:
                if await _confirm_exit(client):
                    return
                pending_lines.clear()
                continue

            if stripped in _HELP_WORDS:
                print(banner())
                print(_command_list())
                continue

            try:
                argv = shlex.split(stripped)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                continue

            # A bare "help" anywhere (e.g. "throttle help", "throttle speed
            # help") means the same thing a user typing "-h" there would get
            # - argparse itself only recognizes "-h"/"--help", so "help" as
            # a subcommand name is otherwise an "invalid choice" error one
            # level down instead of the help text the user actually wants.
            argv = ["-h" if token == "help" else token for token in argv]

            if argv[:2] == ["throttle", "sniff"]:
                print(i18n.t("cli.shell_sniff_needs_own_terminal"), file=sys.stderr)
                continue

            # "speed <loco> [at] <pct> [for D] [up D] [down D] [forward|reverse]"
            # - a friendlier alternative to "speed <loco> <pct> --hold D
            # --rampup D --rampdown D" for typing at a live prompt (issue
            # #27). Only engaged when a sentence keyword is actually
            # present, so a plain "speed 3 40" is completely unaffected and
            # still goes through the ordinary argparse shortcut below. A
            # selected loco (issue #74) can stand in for the leading loco
            # token here too, same as it can for the plain "speed <pct>"
            # form below via _inject_selected_loco - see
            # _parse_sentence_with_selection.
            selected_name = selected["name"] if selected else None
            if argv and argv[0] == "speed" and any(t in _SENTENCE_KEYWORDS for t in argv[1:]):
                sentence_args = _parse_sentence_with_selection(
                    _parse_speed_sentence, argv[1:], selected_name
                )
                if sentence_args is not None:
                    await _dispatch_speed_sentence(sentence_args, client)
                    continue

            # "move <loco> [forward|reverse] [at] <pct> [for D] [up D] [down D]"
            # - the loco-first sibling of the "speed" sentence form above
            # (issue #27). "move" isn't a real argparse command, so any
            # match attempt here is the only handling it gets. Same
            # selected-loco fallback as "speed" above.
            if argv and argv[0] == "move":
                sentence_args = _parse_sentence_with_selection(
                    _parse_move_sentence, argv[1:], selected_name
                )
                if sentence_args is not None:
                    await _dispatch_speed_sentence(sentence_args, client)
                    continue
                print(i18n.t("cli.shell_move_sentence_invalid"), file=sys.stderr)
                continue

            # "select <loco>" / "clear" - shell-only sentence forms (issue
            # #74) that store a per-session selected locomotive so later
            # commands can omit the loco positional entirely. Like "move"
            # above, neither is a real argparse leaf, so they're handled
            # here before parsing rather than via the parser tree.
            if argv and argv[0] == "select":
                if len(argv) != 2 or not argv[1]:
                    print(i18n.t("cli.shell_select_usage"), file=sys.stderr)
                    continue
                try:
                    roster = await get_roster()
                    entry = resolve_roster_entry(argv[1], roster)
                except JmriError as exc:
                    print(i18n.error(exc), file=sys.stderr)
                    continue
                selected = entry
                _PROMPT = f"{entry['name']}> "
                print(
                    i18n.t(
                        "cli.shell_select_confirm",
                        name=entry["name"],
                        address=entry["address"],
                    )
                )
                continue

            if stripped == "clear":
                if selected is None:
                    print(i18n.t("cli.shell_clear_no_selection"), file=sys.stderr)
                else:
                    print(i18n.t("cli.shell_clear_confirm", name=selected["name"]))
                    selected = None
                    _PROMPT = "jmri-cli> "
                continue

            if selected is not None:
                argv = _inject_selected_loco(parser, argv, selected["name"])

            try:
                args = parser.parse_args(argv)
            except SystemExit:
                continue

            kwargs = {"client": client} if is_ws_func(args.func) else {}
            try:
                await args.func(args, **kwargs)
            except JmriError as exc:
                print(i18n.error(exc), file=sys.stderr)
    finally:
        _PROMPT = "jmri-cli> "
        _save_history()
        await _cancel_pending_holds()
        await _release_held_throttles(client)
        await client.close()
