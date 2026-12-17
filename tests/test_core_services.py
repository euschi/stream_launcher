"""Servizi: file INI, validazione, catalogo, duplicati, impostazioni globali."""
import stat

import pytest

from conftest import PNG, ROOT
from stream_launcher import core
from stream_launcher.core import LauncherError, Proxy, Service


def write_ini(name: str, text: str) -> None:
    core.SERVICES_DIR.mkdir(parents=True, exist_ok=True)
    (core.SERVICES_DIR / f"{name}.ini").write_text(text, encoding="utf-8")


# --- proxy


@pytest.mark.parametrize("proxy, enabled, extension, text", [
    (Proxy(), False, False, "nessun proxy"),
    (Proxy("http", "", 80), False, False, "nessun proxy"),
    (Proxy("socks5", "h", 1080), True, False, "SOCKS5 h:1080"),
    (Proxy("socks5", "h", 1080, "u", "p"), True, True, "SOCKS5 h:1080 con credenziali"),
    (Proxy("https", "h", 443), True, True, "HTTPS h:443"),
])
def test_proxy_properties(proxy, enabled, extension, text):
    assert (proxy.enabled, proxy.needs_extension, proxy.describe()) == (enabled, extension, text)


@pytest.mark.parametrize("text, expected", [
    ("", Proxy()),
    ("none", Proxy()),
    ("host:3128", Proxy("http", "host", 3128)),
    ("socks5h://host:1080", Proxy("socks5", "host", 1080)),
    ("https://ut%40x:p%3Aw@host:8443", Proxy("https", "host", 8443, "ut@x", "p:w")),
])
def test_parse_proxy_url(text, expected):
    assert core.parse_proxy_url(text) == expected


@pytest.mark.parametrize("text, message", [
    ("ftp://host:21", "non supportato"),
    ("http://host:99999", "Porta"),
    ("http://host", "host e porta"),
])
def test_parse_proxy_url_errors(text, message):
    with pytest.raises(LauncherError, match=message):
        core.parse_proxy_url(text)


# --- indirizzi, id, domini


def test_normalize_url():
    assert core.normalize_url(" example.com/a ") == "https://example.com/a"
    assert core.normalize_url("HTTP://Example.com") == "http://Example.com"
    for bad in ("", "ftp://x", "https://"):
        with pytest.raises(LauncherError, match="non valido"):
            core.normalize_url(bad)


def test_ids_and_domains():
    assert core.slugify("Netflix: USA!") == "netflix-usa"
    assert core.slugify("!!!") == "servizio"
    assert core.split_domains(" .Sky.it, nowtv.it  max.com") == ["sky.it", "nowtv.it", "max.com"]
    with pytest.raises(LauncherError, match="non valido"):
        core.validate_id("Non Valido")


def test_unique_id_skips_taken_ids(make_service):
    make_service("demo")
    make_service("demo-2")
    assert core.unique_id("Demo") == "demo-3"


# --- lettura e scrittura


def test_save_and_load_round_trip(make_service):
    svc = make_service(
        icon_url="https://x/i.png", user_agent="windows", addons=["amo:a", "chrome:b"],
        proxy=Proxy("socks5", "h", 1080, "u", "p%w"), passwords="off", login_domains=["a.it", "b.it"])
    assert core.load_service("demo") == svc
    assert stat.S_IMODE(svc.config_path.stat().st_mode) == 0o600  # contiene la password del proxy


@pytest.mark.parametrize("text, message", [
    ("senza sezione", "file non valido"),
    ("[service]\nname = x\n", "manca l'indirizzo"),
    ("[service]\nurl = https://x\n[proxy]\ntype = gopher\n", "non supportato"),
    ("[service]\nurl = https://x\n[proxy]\nport = abc\n", "porta del proxy"),
])
def test_invalid_files(text, message, capsys):
    write_ini("rotto", text)
    with pytest.raises(LauncherError, match=message):
        core.load_service("rotto")
    assert core.list_services() == []  # gli altri servizi restano utilizzabili
    assert "Ignoro rotto.ini" in capsys.readouterr().err


def test_load_missing_service():
    assert core.list_services() == []
    with pytest.raises(LauncherError, match="inesistente"):
        core.load_service("manca")


@pytest.mark.parametrize("changes, message", [
    ({"name": "  "}, "nome"),
    ({"url": "ftp://x"}, "http"),
    ({"proxy": Proxy("gopher", "h", 1)}, "non supportato"),
    ({"proxy": Proxy("http", "", 0)}, "host e porta"),
])
def test_validate_service(changes, message):
    with pytest.raises(LauncherError, match=message):
        core.validate_service(Service(**{"id": "x", "name": "X", "url": "https://x", **changes}))


# --- catalogo e servizi personalizzati


def test_templates_are_valid():
    templates = core.list_templates()
    assert {"netflix", "primevideo", "youtube"} <= {t.id for t in templates}
    for t in templates:
        core.validate_service(t)


def test_add_from_template(runtime):
    icon = core.catalog_icon_path("netflix")
    icon.parent.mkdir(parents=True)
    icon.write_bytes(PNG)
    svc = core.add_from_template("netflix")
    assert (svc.id, svc.name) == ("netflix", "Netflix")
    assert svc.icon_path.read_bytes() == PNG  # riusa l'icona del catalogo
    assert svc.desktop_path.is_file()
    assert core.add_from_template("netflix", name="Bis").id == "netflix-2"
    with pytest.raises(LauncherError, match="Esiste già"):
        core.add_from_template("netflix", new_id="netflix")
    with pytest.raises(LauncherError, match="inesistente"):
        core.add_from_template("manca")


def test_add_custom_service(runtime, web, tmp_path):
    web.pages["https://www.google.com/s2/favicons?domain=tv.example.com"] = PNG
    (tmp_path / "manifest.json").write_text("{}")
    svc = core.add_custom_service(" Mia TV ", "tv.example.com", addons=[str(tmp_path)])
    assert (svc.id, svc.name, svc.url) == ("mia-tv", "Mia TV", "https://tv.example.com")
    assert svc.icon_path.read_bytes() == PNG
    with pytest.raises(LauncherError, match="Esiste già"):
        core.add_custom_service("Altro", "x.it", new_id="mia-tv")
    with pytest.raises(LauncherError, match="vuoto"):
        core.add_custom_service(" ", "x.it")


def test_fetch_catalog_icons(web):
    web.pages["https://"] = PNG
    total = len(core.list_templates())
    assert core.fetch_catalog_icons() == total
    assert core.fetch_catalog_icons() == 0  # già scaricate


def test_fetch_icon_offline_leaves_no_file():
    svc = Service("x", "X", "https://x.it")
    core.fetch_icon(svc)
    assert not svc.icon_path.exists()


# --- duplica, elimina


def test_duplicate_service(make_service):
    src = make_service(addons=["amo:a"], proxy=Proxy("http", "h", 80))
    src.profile_dir.mkdir(parents=True)
    (src.profile_dir / "cookies.sqlite").write_text("c")
    (src.profile_dir / "cache2").mkdir()
    dst = core.duplicate_service("demo", "Demo USA", copy_profile=True)
    assert (dst.id, dst.proxy, dst.addons) == ("demo-usa", src.proxy, src.addons)
    assert dst.proxy is not src.proxy
    assert [p.name for p in dst.profile_dir.iterdir()] == ["cookies.sqlite"]  # cache esclusa
    assert dst.icon_path.is_file()
    with pytest.raises(LauncherError, match="Esiste già"):
        core.duplicate_service("demo", "X", new_id="demo-usa")


def test_running_service_cannot_be_copied_or_removed(make_service, open_profile):
    svc = make_service()
    open_profile(svc)
    with pytest.raises(LauncherError, match="Chiudi"):
        core.duplicate_service("demo", "Copia", copy_profile=True)
    with pytest.raises(LauncherError, match="Chiudi"):
        core.remove_service("demo")
    assert svc.config_path.is_file()


@pytest.mark.parametrize("keep", [True, False])
def test_remove_service(make_service, keep):
    svc = make_service()
    core.refresh_desktop_entry(svc)
    svc.profile_dir.mkdir(parents=True)
    core.remove_service("demo", keep_profile=keep)
    assert svc.profile_dir.is_dir() is keep
    assert not (svc.config_path.exists() or svc.icon_path.exists() or svc.desktop_path.exists())


# --- impostazioni globali


def test_preferences():
    assert core.get_pref("theme", "auto") == "auto"
    core.set_pref("theme", "dark")
    core.set_pref("close_action", "quit")
    assert (core.get_pref("theme"), core.get_pref("close_action")) == ("dark", "quit")


def test_unknown_channel_falls_back_to_default():
    assert core.runtime_channel() == "esr"
    core._set_runtime_channel("release")
    assert core.runtime_channel() == "release"
    core._set_runtime_channel("nightly")
    assert core.runtime_channel() == "esr"


def test_autostart():
    core.set_autostart(True)
    path = core.autostart_path()
    assert f"Exec={core.CLI_PATH} tray" in path.read_text()
    core.set_autostart(False)
    assert not path.exists() and core.get_pref("autostart") == "off"


def test_move_storage(make_service):
    svc = make_service()
    svc.profile_dir.mkdir(parents=True)
    dest = ROOT / "home" / "ssd"
    assert core.move_storage(str(dest)) == dest
    assert (dest / "firefox/firefox").is_file() and (dest / "profiles/demo").is_dir()
    assert not core.RUNTIME_DIR.exists()
    assert core._storage_root() == dest  # valido dal prossimo avvio


def test_move_storage_back_to_default(monkeypatch):
    monkeypatch.setattr(core, "STORAGE_DIR", ROOT / "home" / "ssd")
    core.move_storage(str(core.DATA_DIR))
    assert core._storage_root() == core.DATA_DIR


def test_move_storage_errors(make_service, open_profile):
    svc = make_service()
    with pytest.raises(LauncherError, match="già in"):
        core.move_storage(str(core.STORAGE_DIR))
    with pytest.raises(LauncherError, match="dentro"):
        core.move_storage(str(core.STORAGE_DIR / "sotto"))
    blocker = ROOT / "home" / "file"
    blocker.write_text("")
    with pytest.raises(LauncherError, match="Non posso usare"):
        core.move_storage(str(blocker / "sotto"))
    (ROOT / "home" / "pieno" / "firefox").mkdir(parents=True)
    with pytest.raises(LauncherError, match="esiste già: firefox"):
        core.move_storage(str(ROOT / "home" / "pieno"))
    open_profile(svc)
    with pytest.raises(LauncherError, match="Chiudi prima: Demo"):
        core.move_storage(str(ROOT / "home" / "altro"))
