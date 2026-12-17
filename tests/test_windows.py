"""Codice per Windows provato su qualunque sistema, con API di sistema finte.

Le API vere le esercita windows/smoke_test.py nella CI su Windows.
"""
import base64
import ctypes
import importlib
import importlib.util
import json
import sys
import types
import uuid
from ctypes import POINTER, c_int, c_void_p, c_wchar_p, wintypes
from pathlib import Path

import pytest

import stream_launcher
from conftest import PNG
from fakecom import E_FAIL, FUNCTYPE, ComObject
from stream_launcher import core, passwords
from stream_launcher.core import LauncherError
from stream_launcher.passwords import PasswordError, Source

aead = pytest.importorskip("cryptography.hazmat.primitives.ciphers.aead")


# --------------------------------------------------------------------------- core


def test_windows_paths(monkeypatch, tmp_path):
    """I percorsi si calcolano all'import: si carica una seconda copia del modulo."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    spec = importlib.util.spec_from_file_location("stream_launcher._core_win", core.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    with monkeypatch.context() as m:
        m.setattr(sys, "platform", "win32")
        spec.loader.exec_module(module)
    assert module.DATA_DIR == tmp_path / "local/stream-launcher"
    assert module.CONFIG_DIR == tmp_path / "roaming/stream-launcher"
    assert module.APPS_DIR.is_relative_to(tmp_path / "roaming/Microsoft")
    assert "os=win64" in module.RUNTIME_URLS["esr"] and module.firefox_binary().name == "firefox.exe"


def test_shortcuts(windows, make_service, capsys):
    make_service("a", "Netflix: prova")
    make_service("b", "Netflix prova")  # stesso nome di file del precedente
    make_service("c", "???")
    make_service("d", "rotto")
    core.sync_desktop_entries()
    assert {p.stem for p in core.APPS_DIR.glob("*.lnk")} == {"Stream Launcher", "Netflix prova", "Netflix prova (a)", "c"}
    link = json.loads((core.APPS_DIR / "c.lnk").read_text())
    assert link["args"].endswith("run c") and link["aumid"] == "aumid:c" and link["icon"].endswith("c.ico")
    assert "Collegamento «rotto» non creato" in capsys.readouterr().err
    core.remove_service("c")
    assert not (core.APPS_DIR / "c.lnk").exists()


def test_refresh_entry_and_autostart(windows, make_service):
    core.refresh_desktop_entry(make_service())
    assert (core.APPS_DIR / "Demo.lnk").is_file()
    core.autostart_path().parent.mkdir(parents=True, exist_ok=True)
    core.set_autostart(True)
    assert json.loads(core.autostart_path().read_text())["args"].endswith("tray")
    assert core.entries_outdated() is False


def test_png_to_ico(make_service):
    svc = make_service()
    ico = Path(core._png_to_ico(svc))
    data = ico.read_bytes()
    assert data[:6] == b"\0\0\1\0\1\0" and (data[6], data[7]) == (64, 32) and data[22:] == PNG
    svc.icon_path.write_bytes(data)  # il sito ha dato direttamente un .ico
    assert Path(core._png_to_ico(svc)).read_bytes() == data
    svc.icon_path.write_bytes(b"<svg/>")
    assert core._png_to_ico(svc) == ""
    svc.icon_path.unlink()
    assert core._png_to_ico(svc) == ""


def test_profile_icon(windows, make_service):
    svc = make_service()
    icon = svc.profile_dir / "stream-launcher-icon.ico"
    core.prepare_profile(svc)
    assert icon.read_bytes().endswith(PNG)
    svc.icon_path.unlink()
    core.prepare_profile(svc)
    assert not icon.exists()


def test_profile_running_uses_exclusive_lock(windows, monkeypatch, tmp_path):
    assert not core.profile_running(tmp_path)
    (tmp_path / "parent.lock").write_text("")
    assert not core.profile_running(tmp_path)

    def locked(*_args):
        raise PermissionError

    monkeypatch.setattr(core, "open", locked, raising=False)
    assert core.profile_running(tmp_path)


def test_launch_is_detached(windows, make_service, procs):
    svc = make_service()
    core.firefox_binary().write_text("")
    core.launch(svc)
    cmd, kwargs = procs.spawned[0]
    assert cmd == [str(core.firefox_binary()), "--profile", str(svc.profile_dir), svc.url]
    assert kwargs["creationflags"] == 8 | 512


def test_pythonw_avoids_the_console(windows, monkeypatch, tmp_path):
    (tmp_path / "pythonw.exe").write_text("")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    assert core.self_command("tray")[0] == str(tmp_path / "pythonw.exe")


def test_runtime_installer_is_extracted(windows, web, monkeypatch):
    web.pages["https://download.mozilla.org"] = b"MZ"

    def extract(cmd, **_kwargs):
        out = Path(cmd[1].removeprefix("/ExtractDir=")) / "core"
        out.mkdir(parents=True)
        (out / "firefox.exe").write_text("")

    monkeypatch.setattr(core.subprocess, "run", extract)
    core.install_runtime("esr")
    assert core.runtime_installed()
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: None)
    with pytest.raises(LauncherError, match="non riconosciuto"):
        core.install_runtime("esr")


# --------------------------------------------------------------------------- winshell


@pytest.fixture
def winshell(monkeypatch):
    """winshell si importa solo dove c'è WINFUNCTYPE: se manca lo si sostituisce."""
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", FUNCTYPE, raising=False)
    saved = sys.modules.pop("stream_launcher.winshell", None)
    yield importlib.import_module("stream_launcher.winshell")
    sys.modules.pop("stream_launcher.winshell", None)
    if hasattr(stream_launcher, "winshell"):
        del stream_launcher.winshell
    if saved:
        sys.modules["stream_launcher.winshell"] = saved


class ShellLink:
    """IShellLinkW + IPropertyStore + IPersistFile che registrano ciò che ricevono."""

    def __init__(self, ws, save_result=0):
        self.seen, self.save_result = {}, save_result

        def record(name):
            def method(_this, *args):
                self.seen[name] = args
                return 0
            return method

        def set_value(_this, key, value):
            self.seen["pid"] = key[0].pid
            self.seen["aumid"] = ctypes.wstring_at(value[0].value)
            return 0

        def save(_this, path, remember):
            self.seen["save"] = (path, remember)
            return self.save_result

        def query(_this, iid, out):
            wanted = str(uuid.UUID(bytes_le=bytes(iid[0].data))).upper()
            out[0] = c_void_p({ws.IID_PROPERTY_STORE: self.store, ws.IID_PERSIST_FILE: self.persist}[wanted].address)
            return 0

        text = (c_wchar_p,)
        self.store = ComObject({6: ((POINTER(ws.PROPERTYKEY), POINTER(ws.PROPVARIANT)), set_value), 7: ((), record("commit"))})
        self.persist = ComObject({6: ((c_wchar_p, c_int), save)})
        self.link = ComObject({
            0: ((POINTER(ws.GUID), POINTER(c_void_p)), query), 7: (text, record("desc")), 9: (text, record("workdir")),
            11: (text, record("args")), 17: ((c_wchar_p, c_int), record("icon")), 20: (text, record("target"))})

    def install(self, monkeypatch, result=0):
        def create(_clsid, _outer, _context, _iid, out):
            out._obj.value = self.link.address
            return result

        ole32 = types.SimpleNamespace(CoInitializeEx=lambda *_: 0, CoCreateInstance=create)
        monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(ole32=ole32), raising=False)

    @property
    def released(self):
        return self.link.released, self.store.released, self.persist.released


def test_create_shortcut(winshell, monkeypatch):
    com = ShellLink(winshell)
    com.install(monkeypatch)
    winshell.create_shortcut("a.lnk", "x.exe", "run a", "C:\\", "Desc", "a.ico", "123")
    assert com.seen == {"target": ("x.exe",), "args": ("run a",), "workdir": ("C:\\",), "desc": ("Desc",),
                        "icon": ("a.ico", 0), "pid": 5, "aumid": "123", "commit": (), "save": ("a.lnk", 1)}
    assert com.released == (1, 1, 1)


def test_create_shortcut_without_icon_and_aumid(winshell, monkeypatch):
    com = ShellLink(winshell)
    com.install(monkeypatch)
    winshell.create_shortcut("a.lnk", "x.exe", "", "", "", "", "")
    assert "icon" not in com.seen and "aumid" not in com.seen and com.released == (1, 0, 1)


def test_create_shortcut_errors(winshell, monkeypatch):
    com = ShellLink(winshell, save_result=E_FAIL)
    com.install(monkeypatch)
    with pytest.raises(OSError, match="0x80004005"):
        winshell.create_shortcut("a.lnk", "x", "", "", "", "", "")
    assert com.released == (1, 0, 1)  # niente perdite anche in caso di errore
    com.install(monkeypatch, result=E_FAIL)
    with pytest.raises(OSError, match="ShellLink non disponibile"):
        winshell.create_shortcut("a.lnk", "x", "", "", "", "", "")


def test_firefox_aumid(winshell):
    assert winshell.firefox_aumid("") == "0"
    assert winshell.firefox_aumid("a") == str(0x9E3779B9 * ord("a") % 2**32)


# --------------------------------------------------------------------------- password


@pytest.fixture
def win_passwords(monkeypatch, tmp_path):
    """passwords.py convinto di essere su Windows, con DPAPI finta (XOR) e LOCALAPPDATA temporanea."""
    monkeypatch.setattr(passwords, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    buffers, freed = [], []

    def crypt(inp, _d, _e, _r, _p, _flags, out):
        data = ctypes.string_at(inp._obj.pbData, inp._obj.cbData)
        if data == b"rotto":
            return 0
        buf = ctypes.create_string_buffer(bytes(b ^ 0x55 for b in data), len(data))
        buffers.append(buf)
        out._obj.cbData, out._obj.pbData = len(data), ctypes.cast(buf, POINTER(ctypes.c_char))
        return 1

    api = types.SimpleNamespace(
        crypt32=types.SimpleNamespace(CryptProtectData=crypt, CryptUnprotectData=crypt),
        kernel32=types.SimpleNamespace(LocalFree=freed.append))
    monkeypatch.setattr(ctypes, "windll", api, raising=False)
    return types.SimpleNamespace(root=tmp_path, api=api, freed=freed)


def test_dpapi(win_passwords):
    assert passwords._dpapi(passwords._dpapi(b"segreto", True), False) == b"segreto"
    assert len(win_passwords.freed) == 2
    with pytest.raises(PasswordError, match="DPAPI"):
        passwords._dpapi(b"rotto", True)


def test_encrypted_store(win_passwords):
    passwords.save_store({"logins": []})
    assert b"logins" not in passwords._store_file().read_bytes()
    assert passwords.load_store() == {"logins": []}
    passwords.clear_store()
    assert passwords.load_store() == {}


def fake_winreg(monkeypatch, values: dict):
    class Key(str):
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    def open_key(_root, path):
        name = path.rsplit("https\\", 1)[1]
        if name not in values:
            raise FileNotFoundError(path)
        return Key(name)

    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(
        HKEY_CURRENT_USER=1, OpenKey=open_key, QueryValueEx=lambda key, _name: (values[key], 1)))


def test_default_browser(win_passwords, monkeypatch):
    fake_winreg(monkeypatch, {"UserChoice": "MSEdgeHTM"})
    source = passwords.default_browser()
    assert (source.desktop_id, source.name) == ("microsoft-edge", "Microsoft Edge")
    fake_winreg(monkeypatch, {"UserChoiceLatest\\ProgId": "FirefoxURL-123"})
    assert passwords.default_browser() is None
    fake_winreg(monkeypatch, {})
    assert passwords.default_browser() is None


def test_installed_browsers(win_passwords):
    (win_passwords.root / "Google/Chrome/User Data/Default").mkdir(parents=True)
    assert [b.desktop_id for b in passwords.installed_browsers()] == ["google-chrome"]


KEY, APP_KEY = b"k" * 32, b"a" * 32


def seal(prefix: bytes, key: bytes, text: str) -> bytes:
    return prefix + b"n" * 12 + aead.AESGCM(key).encrypt(b"n" * 12, text.encode(), None)


def edge(root: Path, **os_crypt) -> Source:
    (root / "Default").mkdir(parents=True, exist_ok=True)
    encoded = {k: base64.b64encode(v).decode() for k, v in os_crypt.items()}
    (root / "Local State").write_text(json.dumps({"os_crypt": encoded}))
    return Source("microsoft-edge", "Edge", root / "Default", "")


def test_decryptor(win_passwords, monkeypatch):
    monkeypatch.setattr(passwords, "_elevator_decrypt", lambda browser, blob: APP_KEY)
    source = edge(win_passwords.root, encrypted_key=b"DPAPI" + passwords._dpapi(KEY, True),
                  app_bound_encrypted_key=b"APPBblob")
    d = passwords.WindowsDecryptor(source)
    assert d.decrypt(seal(b"v10", KEY, "uno")) == "uno"
    assert d.decrypt(seal(b"v20", APP_KEY, "due")) == "due"
    assert d.decrypt(passwords._dpapi(b"vecchia", True)) == "vecchia"
    with pytest.raises(PasswordError, match="corrotto"):
        d.decrypt(seal(b"v10", APP_KEY, "x"))


def test_decryptor_problems(win_passwords):
    root = win_passwords.root
    d = passwords.WindowsDecryptor(Source("microsoft-edge", "Edge", root / "manca/Default", ""))
    assert "Local State di Edge non leggibile" in d.problem
    d = passwords.WindowsDecryptor(edge(root, encrypted_key=b"altro"))
    assert "formato della chiave sconosciuto" in d.problem and "nessuna chiave app-bound" in d.app_problem
    with pytest.raises(PasswordError, match="sconosciuto"):
        d.decrypt(b"v10xxx")
    with pytest.raises(PasswordError, match="app-bound"):
        d.decrypt(b"v20xxx")
    with pytest.raises(PasswordError, match="chiave di Edge non leggibile"):
        passwords.read_logins(edge(root, encrypted_key=b"altro"), ["netflix.com"])  # nessuna chiave utilizzabile
    d = passwords.WindowsDecryptor(edge(root, app_bound_encrypted_key=b"altro"))
    assert "app-bound sconosciuto" in d.app_problem


class Elevator:
    """IElevator finto: DecryptData (slot 5) toglie il prefisso «cifrato:» dalla BSTR ricevuta."""

    def __init__(self, win, monkeypatch, result=0, create_error=None):
        self.bstrs, self.freed, self.uninitialized = {}, [], 0

        def decrypt(_this, bstr_in, out, last_error):
            last_error[0] = 7
            if result == 0:
                out[0] = c_void_p(alloc(self.bstrs[bstr_in].raw.removeprefix(b"cifrato:"), None))
            return result

        self.com = ComObject({5: ((c_void_p, POINTER(c_void_p), POINTER(wintypes.DWORD)), decrypt)})

        def alloc(blob, _size):
            buf = ctypes.create_string_buffer(blob, len(blob))
            self.bstrs[ctypes.addressof(buf)] = buf
            return ctypes.addressof(buf)

        def length(bstr):
            return len(self.bstrs[bstr.value])

        def create(_clsid, _outer, context, _iid, out):
            assert context == 4  # CLSCTX_LOCAL_SERVER
            if create_error:
                raise create_error
            out._obj.value = self.com.address

        def uninitialize():
            self.uninitialized += 1

        win.api.oleaut32 = types.SimpleNamespace(
            SysAllocStringByteLen=alloc, SysStringByteLen=length, SysFreeString=lambda b: self.freed.append(b.value))
        win.api.ole32 = types.SimpleNamespace(CoInitializeEx=lambda *_: 0, CoUninitialize=uninitialize)
        monkeypatch.setattr(ctypes, "WINFUNCTYPE", FUNCTYPE, raising=False)
        monkeypatch.setattr(ctypes, "oledll", types.SimpleNamespace(ole32=types.SimpleNamespace(
            CLSIDFromString=lambda _text, _guid: 0, CoCreateInstance=create, CoSetProxyBlanket=lambda *_: 0)), raising=False)


def test_elevator(win_passwords, monkeypatch):
    service = Elevator(win_passwords, monkeypatch)
    assert passwords._elevator_decrypt("google-chrome", b"cifrato:chiave") == b"chiave"
    assert sorted(service.freed) == sorted(service.bstrs) and len(service.freed) == 2
    assert (service.com.released, service.uninitialized) == (1, 1)


def test_elevator_errors(win_passwords, monkeypatch):
    with pytest.raises(PasswordError, match="non ha un servizio"):
        passwords._elevator_decrypt("chromium", b"")
    service = Elevator(win_passwords, monkeypatch, result=E_FAIL)
    with pytest.raises(PasswordError, match=r"0x80004005 \(last_error 7\)"):
        passwords._elevator_decrypt("google-chrome", b"x")
    assert service.com.released == 1 and len(service.freed) == 1
    service = Elevator(win_passwords, monkeypatch, create_error=OSError("classe non registrata"))
    with pytest.raises(PasswordError, match="classe non registrata"):
        passwords._elevator_decrypt("google-chrome", b"x")
    assert service.com.released == 0 and service.uninitialized == 1
