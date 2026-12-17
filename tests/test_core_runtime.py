"""Runtime Firefox, profilo, tema, avvio e voci di menu su Linux."""
import io
import json
import os
import sys
import tarfile
from pathlib import Path

import pytest

from stream_launcher import core, passwords
from stream_launcher.core import LauncherError, Proxy


def firefox_tar(names=("firefox/firefox",)) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in [*((n, b"bin") for n in names), ("firefox/application.ini", b"[App]\nVersion=141.0\n")]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


# --- runtime


def test_install_runtime(web):
    assert core.runtime_version() == ""
    web.pages[core.RUNTIME_URLS["release"]] = firefox_tar()
    assert core.install_runtime("release") == "141.0"
    assert core.runtime_installed() and core.runtime_channel() == "release"
    assert (core.RUNTIME_DIR / "distribution/policies.json").is_file()
    assert (core.RUNTIME_DIR / "stream-launcher.cfg").is_file()


def test_ensure_runtime_downloads_only_once(web):
    web.pages[core.RUNTIME_URLS["esr"]] = firefox_tar()
    core.ensure_runtime()
    core.ensure_runtime()
    assert len(web.requests) == 1


def test_install_runtime_errors(web):
    with pytest.raises(LauncherError, match="Canale"):
        core.install_runtime("nightly")
    with pytest.raises(LauncherError, match="Download fallito"):
        core.install_runtime("esr")
    web.pages["https://download.mozilla.org"] = b"non un archivio"
    with pytest.raises(LauncherError, match="Estrazione"):
        core.install_runtime("esr")
    web.pages["https://download.mozilla.org"] = firefox_tar(names=())
    with pytest.raises(LauncherError, match="non riconosciuto"):
        core.install_runtime("esr")
    assert not core.runtime_installed()


def test_runtime_version_without_version_line(runtime):
    (runtime / "application.ini").write_text("[App]\n")
    assert core.runtime_version() == ""


# --- profilo in uso


def test_profile_running(make_service, open_profile, monkeypatch):
    svc = make_service()
    assert not core.profile_running(svc.profile_dir)
    open_profile(svc)
    assert core.profile_running(svc.profile_dir)

    def kill(error):
        def fake(_pid, _sig):
            raise error
        return fake

    monkeypatch.setattr(os, "kill", kill(ProcessLookupError()))
    assert not core.profile_running(svc.profile_dir)  # lock rimasto dopo un crash
    monkeypatch.setattr(os, "kill", kill(PermissionError()))
    assert core.profile_running(svc.profile_dir)


def test_profile_lock_without_pid(tmp_path):
    (tmp_path / "lock").symlink_to("altro")
    assert not core.profile_running(tmp_path)


# --- preferenze generate


def user_js(svc) -> str:
    core.prepare_profile(svc)
    return (svc.profile_dir / "user.js").read_text(encoding="utf-8")


def test_prepare_profile_default(make_service):
    svc = make_service()
    js = user_js(svc)
    assert 'user_pref("browser.startup.homepage", "https://www.demo.it/");' in js
    assert 'user_pref("browser.theme.toolbar-theme", 2);' in js
    assert "general.useragent.override" not in js and 'user_pref("network.proxy.type", 1)' not in js
    assert "--sl-accent" in (svc.profile_dir / "chrome/userChrome.css").read_text(encoding="utf-8")


@pytest.mark.parametrize("theme, value", [("dark", 0), ("light", 1)])
def test_prepare_profile_fixed_theme(make_service, theme, value):
    core.set_pref("theme", theme)
    svc = make_service()
    assert f'user_pref("browser.theme.toolbar-theme", {value});' in user_js(svc)
    css = (svc.profile_dir / "chrome/userChrome.css").read_text(encoding="utf-8")
    assert core.THEMES[theme]["bg"] in css


def test_user_agent_prefs(make_service):
    assert "rv:140.0) Gecko/20100101 Firefox/140.0" in user_js(make_service(user_agent="windows"))
    js = user_js(make_service(user_agent="Mio/1.0"))
    assert 'user_pref("general.useragent.override", "Mio/1.0");' in js and "Win32" not in js


def test_proxy_prefs(make_service):
    js = user_js(make_service(proxy=Proxy("socks4", "h", 1080)))
    assert 'user_pref("network.proxy.socks", "h");' in js
    assert 'user_pref("network.proxy.socks_version", 4);' in js
    assert 'user_pref("network.proxy.failover_direct", false);' in js  # niente uscite in chiaro
    js = user_js(make_service(proxy=Proxy("http", "h", 3128)))
    assert 'user_pref("network.proxy.ssl_port", 3128);' in js


def test_old_managed_prefs_are_removed(make_service):
    svc = make_service()
    svc.profile_dir.mkdir(parents=True)
    prefs = svc.profile_dir / "prefs.js"
    prefs.write_text('user_pref("network.proxy.type", 1);\nuser_pref("mia.pref", 1);\n')
    core.prepare_profile(svc)
    assert prefs.read_text() == 'user_pref("mia.pref", 1);\n'
    core.prepare_profile(svc)
    assert prefs.read_text() == 'user_pref("mia.pref", 1);\n'


# --- password dei servizi


def login(origin, user="io"):
    return {"origin": origin, "username": user, "password": "p"}


def test_sync_passwords(make_service):
    passwords.save_store({"logins": [login("https://www.demo.it"), login("https://altro.it")]})
    svc = make_service()
    staged = svc.profile_dir / passwords.IMPORT_FILE
    core.prepare_profile(svc)
    assert [x["origin"] for x in json.loads(staged.read_text())] == ["https://www.demo.it"]
    svc.passwords = "off"
    core.prepare_profile(svc)
    assert not staged.exists()


def test_login_domains_and_groups(make_service):
    make_service("a", "Uno")
    make_service("b", "Due", login_domains=["demo.it"])
    assert {"demo.it", "netflix.com"} <= set(core.all_login_domains())
    groups = core.login_groups([login("https://x.altro.it"), login("https://www.netflix.com"), login("https://www.demo.it")])
    assert [name for name, _ in groups] == ["Due · Uno", "Netflix", core.OTHER_SITES]


# --- avvio


def test_self_command(monkeypatch):
    assert core.self_command("tray") == [sys.executable, str(core.CLI_PATH), "tray"]
    monkeypatch.setattr(core, "FROZEN", True)
    assert core.self_command("tray") == [str(Path(sys.executable).with_name(core.GUI_EXE)), "tray"]


def test_launch(make_service, open_profile, monkeypatch):
    calls = []
    monkeypatch.setattr(os, "execve", lambda *args: calls.append(args))
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    svc = make_service(addons=["/non/esiste"])
    core.launch(svc)
    path, args, env = calls[0]
    assert path == str(core.firefox_binary()) and args[-1] == svc.url
    assert args[args.index("--class") + 1] == "stream-launcher-demo" and env["MOZ_ENABLE_WAYLAND"] == "1"
    open_profile(svc)
    core.launch(svc)
    assert calls[1][1][-1] == str(svc.profile_dir)  # già aperto: nuova finestra, profilo intatto


def test_launch_detached(procs):
    core.launch_detached("demo")
    cmd, kwargs = procs.spawned[0]
    assert cmd[-2:] == ["run", "demo"] and kwargs["start_new_session"] is True


# --- voci di menu


def test_sync_desktop_entries(make_service, web):
    svc = make_service(name="Riga\nNuova")
    svc.icon_path.unlink()  # offline: si usa l'icona dell'app
    stale = core.APPS_DIR / "stream-launcher-vecchio.desktop"
    stale.parent.mkdir(parents=True)
    stale.write_text("")
    core.sync_desktop_entries()
    text = svc.desktop_path.read_text()
    assert "Name=Riga Nuova\n" in text and f"Icon={core.APP}\n" in text and "Exec=" in text
    assert not stale.exists()
    assert "Name=Stream Launcher\n" in (core.APPS_DIR / "stream-launcher.desktop").read_text()


def test_menu_works_without_desktop_tools(make_service, procs):
    for tool in ("update-desktop-database", "gtk-update-icon-cache"):
        procs.errors[tool] = FileNotFoundError(tool)
    core.sync_desktop_entries()
    assert (core.APPS_DIR / "stream-launcher.desktop").is_file()


def test_entries_outdated(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "APP_ROOT", tmp_path)
    assert core.entries_outdated()  # voci mai create
    core.write_settings_entry()
    assert not core.entries_outdated()
    monkeypatch.setattr(core, "CLI_PATH", tmp_path / "altrove")
    assert core.entries_outdated()
    (tmp_path / ".git").mkdir()
    assert not core.entries_outdated()  # mai dal repo di sviluppo
