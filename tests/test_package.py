"""Versione del pacchetto e punto d'ingresso `python -m stream_launcher`."""
import runpy
import sys
import types

import pytest

import stream_launcher


def test_version_written_by_the_build_wins(monkeypatch):
    monkeypatch.setitem(sys.modules, "stream_launcher._version", types.SimpleNamespace(VERSION="9.01.02"))
    assert stream_launcher._version() == "9.01.02"


def test_version_from_git(monkeypatch):
    monkeypatch.setitem(sys.modules, "stream_launcher._version", None)  # forza ImportError
    version = stream_launcher._version()
    assert version and not version.startswith("v")


def test_version_without_git(monkeypatch, procs):
    monkeypatch.setitem(sys.modules, "stream_launcher._version", None)
    procs.errors["git"] = FileNotFoundError("git")
    assert stream_launcher._version() == "sviluppo"


def test_module_entry_point(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["stream_launcher", "templates"])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module("stream_launcher", run_name="__main__")
    assert exit_info.value.code == 0
    assert "netflix" in capsys.readouterr().out
