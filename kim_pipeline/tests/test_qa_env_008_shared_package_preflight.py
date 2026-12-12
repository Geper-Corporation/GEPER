"""QA-ENV-008: a fresh checkout without ``pip install -e .`` must be told what to do, not die with a bare ``No module named 'shared'``."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

MAIN = Path(__file__).resolve().parents[1] / "main.py"

# Run main.py as __main__ while `shared` is made unimportable (a None entry in sys.modules is how Python records "not importable").
_RUN_WITHOUT_SHARED = "import sys, runpy; sys.modules['shared'] = None; sys.argv = [sys.argv[1], *sys.argv[2:]]; runpy.run_path(sys.argv[0], run_name='__main__')"


def _run(*args: str, hide_shared: bool) -> subprocess.CompletedProcess:
    if hide_shared:
        cmd = [sys.executable, "-c", _RUN_WITHOUT_SHARED, str(MAIN), *args]
    else:
        cmd = [sys.executable, str(MAIN), *args]
    # The repository root on PYTHONPATH is what `pip install -e .` achieves; it makes `shared` importable whatever the interpreter has.
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(MAIN.parents[1]), str(MAIN.parent)])}
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=120, cwd=MAIN.parent, env=env
    )


def _load_main():
    import importlib.util

    spec = importlib.util.spec_from_file_location("kim_main_under_test", MAIN)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(MAIN.parent))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(MAIN.parent))
    return mod


def _cli_whose_command_raises(mod, exc, monkeypatch):
    import argparse

    def boom(_args):
        raise exc

    parser = argparse.ArgumentParser()
    monkeypatch.setattr(parser, "parse_args", lambda: argparse.Namespace(func=boom))
    monkeypatch.setattr(mod, "_build_parser", lambda: parser)


def test_a_missing_shared_package_gets_an_actionable_message_and_exit_2(monkeypatch, capsys):
    mod = _load_main()
    _cli_whose_command_raises(mod, ModuleNotFoundError("No module named 'shared'", name="shared"), monkeypatch)
    try:
        mod.cli()
    except SystemExit as stop:
        assert stop.code == 2
    else:  # pragma: no cover
        raise AssertionError("cli() must exit")
    err = capsys.readouterr().err
    assert "pip install -e ." in err and "shared" in err
    assert "Traceback" not in err


def test_a_submodule_of_shared_is_explained_too(monkeypatch, capsys):
    mod = _load_main()
    _cli_whose_command_raises(mod, ModuleNotFoundError("x", name="shared.process_control"), monkeypatch)
    try:
        mod.cli()
    except SystemExit as stop:
        assert stop.code == 2
    assert "pip install -e ." in capsys.readouterr().err


def test_any_other_missing_module_is_not_swallowed(monkeypatch):
    import pytest

    mod = _load_main()
    _cli_whose_command_raises(mod, ModuleNotFoundError("No module named 'yaml'", name="yaml"), monkeypatch)
    with pytest.raises(ModuleNotFoundError):
        mod.cli()


def test_help_still_works_without_shared():
    # --help / --version never needed `shared`; the guidance must not turn them into errors.
    r = _run("--help", hide_shared=True)
    assert r.returncode == 0, (r.returncode, r.stderr)


def test_with_shared_importable_the_preflight_is_silent():
    r = _run("--help", hide_shared=False)
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "pip install -e ." not in r.stderr


def test_the_quick_start_documents_the_install_step():
    root = MAIN.parents[1]
    assert "pip install -e ." in (root / "docs" / "TEST_ENVIRONMENT.md").read_text(encoding="utf-8")
    assert "pip install -e ." in (root / "docs" / "qa" / "README.md").read_text(encoding="utf-8")
