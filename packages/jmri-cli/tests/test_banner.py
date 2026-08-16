import sys

from jmri_cli import build_parser

# `jmri_cli/__init__.py` does `from jmri_cli.banner import banner`, which
# rebinds the `jmri_cli.banner` attribute to that function — shadowing the
# submodule itself on the package. sys.modules still has the real module
# under this key regardless of that rebinding.
banner_module = sys.modules["jmri_cli.banner"]


async def run(capsys, *argv):
    args = build_parser().parse_args(argv)
    exit_code = await args.func(args)
    out, err = capsys.readouterr()
    return exit_code, out, err


async def test_version_prints_bare_version(capsys):
    code, out, _ = await run(capsys, "version")
    assert code == 0
    assert out.strip() and "\n" not in out.strip()


async def test_version_flags_editable_install_as_dev(capsys, monkeypatch):
    monkeypatch.setattr(banner_module, "_is_editable_install", lambda: True)
    code, out, _ = await run(capsys, "version")
    assert code == 0
    assert out.strip().endswith("+dev")


async def test_version_omits_dev_suffix_for_real_install(capsys, monkeypatch):
    monkeypatch.setattr(banner_module, "_is_editable_install", lambda: False)
    code, out, _ = await run(capsys, "version")
    assert code == 0
    assert not out.strip().endswith("+dev")


async def test_about_prints_name_version_and_repo_url(capsys):
    code, out, _ = await run(capsys, "about")
    assert code == 0
    assert "jmri-cli v" in out
    assert "https://github.com/HO44-PROJECT/MrJ-JMRI-MCP" in out


async def test_version_and_about_need_no_jmri_contact(capsys):
    # No mock_power/mock_roster fixture requested — if either command tried
    # to reach JMRI, respx's default deny-all would raise.
    code_v, _, _ = await run(capsys, "version")
    code_a, _, _ = await run(capsys, "about")
    assert code_v == 0
    assert code_a == 0
