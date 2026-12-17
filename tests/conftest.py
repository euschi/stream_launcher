"""Ambiente isolato per i test: cartelle utente temporanee, niente rete, niente
portachiavi, nessun processo lanciato davvero.

Le variabili d'ambiente vanno impostate prima di importare stream_launcher: i percorsi
sono costanti calcolate all'import.
"""
from __future__ import annotations

import atexit
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="stream-launcher-test-")).resolve()
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)
os.environ.update(
    HOME=str(ROOT / "home"),
    XDG_DATA_HOME=str(ROOT / "data"),
    XDG_CONFIG_HOME=str(ROOT / "config"),
    QT_QPA_PLATFORM="offscreen",
)
for _var in ("DBUS_SESSION_BUS_ADDRESS", "STREAM_LAUNCHER_PASSWORD_BROWSER", "XDG_SESSION_TYPE"):
    os.environ.pop(_var, None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from stream_launcher import core  # noqa: E402

REAL_RUN, REAL_POPEN = subprocess.run, subprocess.Popen
REAL_COMMANDS = {"tar", "git"}  # innocui: si eseguono davvero
PNG = b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + (64).to_bytes(4, "big") + (32).to_bytes(4, "big") + b"\x08\x06\0\0\0"


class Processes:
    """Sostituto di subprocess: registra i comandi e simula secret-tool e xdg-settings."""

    def __init__(self):
        self.runs: list[list[str]] = []
        self.spawned: list[tuple[list[str], dict]] = []
        self.keyring: dict[tuple[str, ...], bytes] = {}
        self.default_browser = ""
        self.errors: dict[str, BaseException] = {}  # programma -> eccezione da sollevare
        self.returncode = 0

    def run(self, cmd, **kwargs):
        name = cmd[0]
        if name in self.errors:
            raise self.errors[name]
        if name in REAL_COMMANDS:
            return REAL_RUN(cmd, **kwargs)
        self.runs.append(list(cmd))
        out, code = b"", self.returncode
        if name == "secret-tool":
            attrs = tuple(a for a in cmd[2:] if not a.startswith("--"))
            if cmd[1] == "store" and not code:
                self.keyring[attrs] = kwargs["input"]
            elif cmd[1] == "clear":
                self.keyring.pop(attrs, None)
            elif cmd[1] == "lookup":
                out = self.keyring.get(attrs, b"")
                code = 0 if out else 1
            return subprocess.CompletedProcess(cmd, code, out, b"bloccato" if code else b"")
        if name == "xdg-settings":
            return subprocess.CompletedProcess(cmd, 0, self.default_browser + "\n", "")
        assert name in ("update-desktop-database", "gtk-update-icon-cache"), f"comando inatteso: {cmd}"
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    def popen(self, cmd, **kwargs):
        if cmd[0] in REAL_COMMANDS:
            return REAL_POPEN(cmd, **kwargs)
        self.spawned.append((list(cmd), kwargs))
        return types.SimpleNamespace(pid=1)


class Web:
    """Sostituto di urlopen: risponde solo agli indirizzi registrati, il resto è offline."""

    def __init__(self):
        self.pages: dict[str, bytes] = {}
        self.requests: list[str] = []

    def urlopen(self, req, timeout=None):
        self.requests.append(req.full_url)
        for prefix, body in self.pages.items():
            if req.full_url.startswith(prefix):
                return io.BytesIO(body)
        raise urllib.error.URLError("offline")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """Ogni test parte da cartelle vuote e non può toccare il sistema dell'utente."""
    for name in ("home", "data", "config"):
        shutil.rmtree(ROOT / name, ignore_errors=True)
        (ROOT / name).mkdir()

    def no_exec(*args):
        raise AssertionError(f"execve inatteso: {args[:2]}")

    monkeypatch.setattr(os, "execve", no_exec)
    assert core.CONFIG_DIR.is_relative_to(ROOT) and core.STORAGE_DIR.is_relative_to(ROOT)


@pytest.fixture(autouse=True)
def procs(monkeypatch) -> Processes:
    fake = Processes()
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr(subprocess, "Popen", fake.popen)
    return fake


@pytest.fixture(autouse=True)
def web(monkeypatch) -> Web:
    fake = Web()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    return fake


@pytest.fixture
def runtime() -> Path:
    """Runtime Firefox finto, già installato."""
    core.RUNTIME_DIR.mkdir(parents=True)
    core.firefox_binary().write_text("#!/bin/sh\n")
    (core.RUNTIME_DIR / "application.ini").write_text("[App]\nName=Firefox\nVersion=140.5.0\n")
    return core.RUNTIME_DIR


@pytest.fixture
def make_service(runtime):
    """Crea un servizio salvato su disco, con icona (così non serve la rete)."""

    def make(service_id="demo", name="Demo", url="https://www.demo.it/", **kwargs) -> core.Service:
        svc = core.Service(id=service_id, name=name, url=url, **kwargs)
        core.save_service(svc)
        core.ICONS_DIR.mkdir(parents=True, exist_ok=True)
        svc.icon_path.write_bytes(PNG)
        return svc

    return make


@pytest.fixture
def open_profile():
    """Simula Firefox aperto sul profilo: symlink `lock` verso un PID vivo."""

    def mark(svc: core.Service, pid: int | None = None) -> None:
        svc.profile_dir.mkdir(parents=True, exist_ok=True)
        (svc.profile_dir / "lock").symlink_to(f"127.0.0.1:+{pid or os.getpid()}")

    return mark


@pytest.fixture
def windows(monkeypatch):
    """Rami Windows di core su qualunque sistema: i collegamenti .lnk diventano file JSON."""
    fake = types.ModuleType("stream_launcher.winshell")

    def create_shortcut(path, target, args, workdir, desc, icon, aumid):
        if "rotto" in path:
            raise OSError("COM non disponibile")
        Path(path).write_text(json.dumps(dict(target=target, args=args, desc=desc, icon=icon, aumid=aumid)))

    fake.create_shortcut = create_shortcut
    fake.firefox_aumid = lambda profile: f"aumid:{Path(profile).name}"
    monkeypatch.setitem(sys.modules, "stream_launcher.winshell", fake)
    monkeypatch.setattr(core, "IS_WIN", True)
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 8, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    monkeypatch.setenv("APPDATA", str(ROOT / "config"))


def make_addon(manifest: dict | None, files: dict[str, bytes] | None = None) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        if manifest is not None:
            zf.writestr("manifest.json", json.dumps(manifest))
        for name, data in (files or {}).items():
            zf.writestr(name, data)
    return out.getvalue()


def wait_until(condition, timeout: float = 5.0) -> None:
    """Fa girare gli eventi Qt finché la condizione non è vera."""
    from PySide6.QtCore import QCoreApplication

    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "condizione non raggiunta in tempo"
        QCoreApplication.processEvents()
        time.sleep(0.005)
