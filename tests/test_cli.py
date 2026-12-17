"""Riga di comando: ogni sottocomando passa da main(), come nell'uso reale."""
import getpass
import io
import sys
import types

import pytest

import stream_launcher
from conftest import make_addon
from stream_launcher import cli, core, passwords, proxytest
from stream_launcher.core import Proxy


@pytest.fixture
def run(capsys):
    def call(*argv, code=0):
        assert cli.main(list(argv)) == code
        captured = capsys.readouterr()
        return captured.err if code else captured.out

    return call


def test_list_and_templates(run, make_service):
    assert "Nessun servizio" in run("list")
    make_service(proxy=Proxy("http", "h", 80))
    assert run("list").split() == ["demo", "Demo", "HTTP", "h:80"]
    assert "netflix" in run("templates")


def test_run_and_menu(run, make_service, monkeypatch):
    from stream_launcher import menu

    launched = []
    monkeypatch.setattr(core, "launch", lambda svc: launched.append(svc.id))
    monkeypatch.setattr(menu, "run", lambda: launched.append("menu"))
    make_service()
    run("run", "demo")
    run("menu")
    assert launched == ["demo", "menu"]
    assert "Errore: Servizio «manca» inesistente." in run("run", "manca", code=1)


def test_keyboard_interrupt(run, make_service, monkeypatch):
    def interrupted(_svc):
        raise KeyboardInterrupt

    monkeypatch.setattr(core, "launch", interrupted)
    make_service()
    run("run", "demo", code=130)


def test_gui_commands(run, monkeypatch):
    calls = []
    fake = types.SimpleNamespace(main=lambda mode, sid: calls.append((mode, sid)) or 0)
    monkeypatch.setitem(sys.modules, "stream_launcher.app", fake)
    monkeypatch.setattr(stream_launcher, "app", fake, raising=False)
    for argv in (["settings", "demo"], ["tray"], []):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        assert e.value.code == 0
    assert calls == [("settings", "demo"), ("tray", None), ("settings", None)]


def test_gui_without_pyside(run, monkeypatch):
    monkeypatch.delattr(stream_launcher, "app", raising=False)
    monkeypatch.setitem(sys.modules, "stream_launcher.app", None)
    assert "Serve PySide6" in run("tray", code=1)


def test_add_duplicate_rename_remove(run, runtime):
    assert "id tv" in run("add", "netflix", "--name", "TV", "--id", "tv")
    assert "Creato «TV 2» (id tv-2)" in run("duplicate", "tv", "--name", "TV 2")
    assert "Rinominato in «Altro»" in run("rename", "tv", "Altro")
    assert "Name=Altro" in core.load_service("tv").desktop_path.read_text()
    assert "Rimosso" in run("remove", "tv-2")
    assert [s.name for s in core.list_services()] == ["Altro"]


def test_new(run, monkeypatch):
    monkeypatch.setattr(core, "ensure_runtime", lambda: None)
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: "segreta")
    out = run("new", "Mia", "mia.it", "--proxy", "socks5://u@h:1080", "--user-agent", "windows", "--login-domains", "a.it,b.it")
    assert "scarico il motore" in out and "Creato «Mia»" in out
    svc = core.load_service("mia")
    assert (svc.proxy.password, svc.user_agent, svc.login_domains) == ("segreta", "windows", ["a.it", "b.it"])


def test_proxy(run, make_service, monkeypatch):
    make_service()
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: "segreta")
    run("proxy", "demo", "--type", "http", "--host", "h", "--port", "80", "--user", "u")
    assert core.load_service("demo").proxy == Proxy("http", "h", 80, "u", "segreta")
    assert "nessun proxy" in run("proxy", "demo", "--off")
    assert "Servono --type" in run("proxy", "demo", "--type", "http", code=1)


def test_proxy_test(run, make_service, monkeypatch):
    make_service()
    monkeypatch.setattr(proxytest, "test_proxy", lambda p, url: proxytest.ProxyTestResult(ip="1.2.3.4"))
    out = run("proxy-test", "demo")
    assert "connessione diretta" in out and "1.2.3.4" in out

    def broken(_proxy, _url):
        raise proxytest.ProxyTestError("giù")

    monkeypatch.setattr(proxytest, "test_proxy", broken)
    assert "proxy non funzionante: giù" in run("proxy-test", "demo", code=1)


def test_passwords(run, monkeypatch):
    assert "Nessuna password importata" in run("passwords", "list")
    assert "Installati: nessuno" in run("passwords", "import", "--browser", "chromium", code=1)
    source = passwords.Source("chromium", "Chromium", core.CONFIG_DIR, "chromium")
    monkeypatch.setattr(passwords, "default_browser", lambda: source)
    logins = [{"origin": "https://www.netflix.com", "username": "io", "password": "segreta"}]
    monkeypatch.setattr(passwords, "read_logins", lambda _s, _d: logins)
    assert "Importati 1 login da Chromium" in run("passwords", "import")
    out = run("passwords", "list")
    assert "https://www.netflix.com  io" in out and "segreta" not in out  # mai le password a schermo
    assert "svuotato" in run("passwords", "clear")
    assert passwords.load_store() == {}

    def locked(_s, _d):
        raise passwords.PasswordError("bloccato")

    monkeypatch.setattr(passwords, "read_logins", locked)
    assert "bloccato" in run("passwords", "import", code=1)


def test_useragent(run, make_service):
    make_service()
    assert "F7111-1331" in run("useragent", "demo", "windows")
    assert "predefinito" in run("useragent", "demo", "default")


def test_addon(run, make_service, tmp_path):
    make_service()
    spec = tmp_path / "a.xpi"
    spec.write_bytes(make_addon({}))
    assert "1 addon" in run("addon", "demo", "add", str(spec))
    assert run("addon", "demo", "list").strip() == str(spec)
    assert "Addon aggiornati." in run("addon", "demo", "update")
    assert "0 addon" in run("addon", "demo", "remove", str(spec))
    assert "non è tra gli addon" in run("addon", "demo", "remove", "x", code=1)
    assert "Indica l'addon" in run("addon", "demo", "add", code=1)


def test_runtime_storage_and_init(run, runtime, monkeypatch, tmp_path):
    installed = []
    monkeypatch.setattr(core, "install_runtime", lambda ch: installed.append(ch) or "141.0")
    assert "140.5.0" in run("runtime", "info")
    assert "Firefox 141.0" in run("runtime", "install", "--channel", "release")
    assert str(core.STORAGE_DIR) in run("storage", "info")
    assert "Indica la cartella" in run("storage", "move", code=1)
    run("init")
    assert core.autostart_path().is_file() and (runtime / "distribution/policies.json").is_file()
    core.set_pref("autostart", "off")
    assert "Firefox 141.0" in run("init", "--update-runtime")
    assert not core.autostart_path().exists() and installed == ["release", None]
    assert str(tmp_path / "ssd") in run("storage", "move", str(tmp_path / "ssd"))


# --- console di Windows


def fake_sys(monkeypatch, stdout):
    fake = types.SimpleNamespace(platform="win32", stdout=stdout, stderr=stdout, stdin=None)
    monkeypatch.setattr(cli, "sys", fake)
    return fake


def test_windows_console_tolerates_any_character(monkeypatch):
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    fake_sys(monkeypatch, out)
    cli._windows_console()
    out.write("日本")  # non esiste in cp1252
    out.flush()
    assert out.buffer.getvalue() == b"??"


@pytest.mark.parametrize("attached", [True, False])
def test_windows_console_without_stdout(monkeypatch, attached):
    import ctypes

    opened = []
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(
        kernel32=types.SimpleNamespace(AttachConsole=lambda _pid: attached)), raising=False)
    monkeypatch.setattr(cli, "open", lambda path, *a, **k: opened.append(str(path)) or io.StringIO(), raising=False)
    fake = fake_sys(monkeypatch, None)
    cli._windows_console()
    assert fake.stdout is fake.stderr and fake.stdin is not None
    assert opened[0] == ("CONOUT$" if attached else str(core.LOG_FILE))
