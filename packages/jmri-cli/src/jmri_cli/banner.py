"""The banner shown by `jmri-cli help`/`-h`/`--help` (at any command level) —
and nowhere else. A real command's output (or an argparse error for an
invalid/unrecognized command) is never preceded by it, so one-shot
invocations stay script/pipe-friendly.

Kept as one static string (not folded into argparse's own description
formatting) so it renders identically everywhere it's shown - one
canonical "front page" for the tool instead of several different first
impressions.

Also home to the `version`/`about` top-level commands (see parser.py) —
same `_version()`/`REPO_URL` the banner itself uses, just printed on
their own so they're scriptable outside the banner (`jmri-cli version`
alone on stdout, no banner prose around it).
"""

import argparse
import json
from importlib.metadata import PackageNotFoundError, distribution, version

from jmri_core import i18n

REPO_URL = "https://github.com/HO44-PROJECT/MrJ-JMRI-MCP"


def _is_editable_install() -> bool:
    """Whether the installed `jmri-cli` is a `pip install -e`/`uv pip install -e`
    editable install rather than a real built wheel.

    An editable install's version comes straight from `pyproject.toml` at
    install time and never updates itself as the source tree changes
    afterward (see issue #72's testing — a dev checkout with local, uncommitted
    edits reported the same version as the last real release, which read as
    a lie). `direct_url.json`'s `dir_info.editable` is the standard
    (PEP 610) way to tell an editable install apart from a normal one.
    """
    try:
        raw = distribution("jmri-cli").read_text("direct_url.json")
        return bool(raw) and json.loads(raw).get("dir_info", {}).get("editable", False)
    except (PackageNotFoundError, TypeError, ValueError):
        return False


def _version() -> str:
    try:
        v = version("jmri-cli")
    except PackageNotFoundError:
        return "dev"
    return f"{v}+dev" if _is_editable_install() else v


def banner() -> str:
    """Build the CLI's welcome banner, with the installed package version."""
    return (
        f"{i18n.t('banner.title', version=_version(), url=REPO_URL)}\n"
        f"{i18n.t('banner.line1')}\n"
        f"{i18n.t('banner.line2')}\n"
    )


async def version_cmd(args: argparse.Namespace) -> int:
    """Print the installed jmri-cli package version, bare (no banner prose).

    Args:
        args: Parsed CLI arguments; no fields used.

    Returns:
        0 always.
    """
    print(_version())
    return 0


async def about_cmd(args: argparse.Namespace) -> int:
    """Print the CLI's name, version, and repo URL — a one-shot,
    scriptable equivalent of the banner's title line.

    Args:
        args: Parsed CLI arguments; no fields used.

    Returns:
        0 always.
    """
    print(i18n.t("banner.title", version=_version(), url=REPO_URL))
    return 0
