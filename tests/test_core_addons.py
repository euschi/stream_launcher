"""Addon: AMO, Chrome Web Store, file locali, conversione e sincronizzazione."""
import io
import json
import zipfile

import pytest

from conftest import make_addon
from stream_launcher import core
from stream_launcher.core import LauncherError, Proxy

CHROME_ID = "abcdefghijklmnop" * 2
AMO_API = "https://addons.mozilla.org/api/v5/addons/addon/"


def read_manifest(xpi: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(xpi)) as zf:
        return json.loads(zf.read("manifest.json"))


def gecko(gid: str) -> dict:
    return {"browser_specific_settings": {"gecko": {"id": gid}}}


def test_crx_headers():
    v3 = b"Cr24" + (3).to_bytes(4, "little") + (2).to_bytes(4, "little") + b"xxZIP"
    v2 = b"Cr24" + (2).to_bytes(4, "little") + (1).to_bytes(4, "little") + (2).to_bytes(4, "little") + b"xyyZIP"
    assert core._zip_offset(v3) == core._zip_offset(v2) == b"ZIP"
    with pytest.raises(LauncherError, match="crx v9"):
        core._zip_offset(b"Cr24" + (9).to_bytes(4, "little"))


def test_chrome_addon_is_converted():
    data = make_addon({"key": "k", "update_url": "u", "background": {"service_worker": "bg.js"}},
                      {"bg.js": b"1", "_metadata/x": b"firma"})
    gid, xpi, signed = core._to_firefox_xpi(data, "Mio Addon")
    manifest = read_manifest(xpi)
    assert (gid, signed) == ("mio-addon@stream-launcher.local", False)
    assert manifest["browser_specific_settings"]["gecko"]["id"] == gid
    assert manifest["background"]["scripts"] == ["bg.js"] and "key" not in manifest and "update_url" not in manifest
    assert zipfile.ZipFile(io.BytesIO(xpi)).namelist() == ["bg.js", "manifest.json"]


def test_signed_addon_is_untouched():
    data = make_addon(gecko("a@b"), {"META-INF/cose.sig": b""})
    assert core._to_firefox_xpi(data, "x") == ("a@b", data, True)
    data = make_addon({}, {"META-INF/mozilla.rsa": b"\x00\x01cert nome@addon.org\x00"})
    assert core._to_firefox_xpi(data, "x")[0] == "nome@addon.org"  # id dal certificato


@pytest.mark.parametrize("data, message", [
    (b"non zip", "archivio"),
    (make_addon(None, {"a": b""}), "manifest.json mancante"),
    (make_addon({}, {"META-INF/cose.sig": b""}), "ricavare l'id"),
])
def test_invalid_addons(data, message):
    with pytest.raises(LauncherError, match=message):
        core._to_firefox_xpi(data, "x")


def test_amo_addon_is_cached(web):
    web.pages[AMO_API + "ublock-origin/"] = json.dumps(
        {"guid": "ublock@x", "current_version": {"file": {"url": "https://amo/u.xpi"}}}).encode()
    web.pages["https://amo/u.xpi"] = make_addon(gecko("altro@x"), {"META-INF/cose.sig": b""})
    addon = core.resolve_addon("amo:ublock-origin")
    assert (addon.id, addon.signed) == ("ublock@x", True)
    assert core.resolve_addon("amo:ublock-origin") == addon and len(web.requests) == 2
    core.resolve_addon("amo:ublock-origin", refresh=True)
    assert len(web.requests) == 4


def test_chrome_web_store_addon(web):
    web.pages["https://clients2.google.com/"] = make_addon({"name": "x"})
    assert core.resolve_addon(f"chrome:{CHROME_ID}").id == f"{CHROME_ID}@stream-launcher.local"


@pytest.mark.parametrize("spec, message", [
    ("amo:../x", "nome AMO"),
    ("amo:manca", "non trovato"),
    ("chrome:corto", "id Chrome"),
    (f"chrome:{CHROME_ID}", "Download fallito"),
    ("/non/esiste.xpi", "inesistente"),
])
def test_resolve_errors(spec, message):
    with pytest.raises(LauncherError, match=message):
        core.resolve_addon(spec)


def test_local_folder_and_file(tmp_path):
    folder = tmp_path / "addon"
    (folder / "js").mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"applications": {"gecko": {"id": "mio@x"}}}))
    (folder / "js/a.js").write_text("1")
    addon = core.resolve_addon(str(folder))
    assert addon.id == "mio@x" and "applications" not in read_manifest(addon.path.read_bytes())
    xpi = tmp_path / "b.xpi"
    xpi.write_bytes(make_addon(gecko("b@x")))
    assert core.resolve_addon(str(xpi)).id == "b@x"


def test_sync_addons(make_service, tmp_path):
    xpi = tmp_path / "b.xpi"
    xpi.write_bytes(make_addon(gecko("b@x")))
    svc = make_service(addons=[str(xpi), "/non/esiste"], proxy=Proxy("socks5", "h", 1080, "u", 'p"w'))
    logged = []
    warnings = core.sync_addons(svc, logged.append)
    ext = svc.profile_dir / "extensions"
    assert warnings == logged and len(warnings) == 1 and "saltato" in warnings[0]
    assert {p.name for p in ext.iterdir()} == {"b@x.xpi", f"{core.PROXY_ADDON_ID}.xpi"}
    with zipfile.ZipFile(ext / f"{core.PROXY_ADDON_ID}.xpi") as zf:
        config = zf.read("config.js").decode()
    assert json.loads(config.removeprefix("const PROXY_CONFIG = ").rstrip(";\n"))["password"] == 'p"w'

    (ext / "a-mano.xpi").write_text("")
    svc.addons, svc.proxy = [], Proxy()
    assert core.sync_addons(svc) == []
    assert [p.name for p in ext.iterdir()] == ["a-mano.xpi"]  # toglie solo i propri


def test_unchanged_addon_is_not_rewritten(make_service, tmp_path):
    path = tmp_path / "x"
    core._write_if_changed(path, b"1")
    before = path.stat().st_mtime_ns
    core._write_if_changed(path, b"1")
    assert path.stat().st_mtime_ns == before


def test_release_channel_warns(make_service, tmp_path):
    core._set_runtime_channel("release")
    xpi = tmp_path / "b.xpi"
    xpi.write_bytes(make_addon(gecko("b@x")))
    svc = make_service(addons=[str(xpi)], proxy=Proxy("https", "h", 443))
    warnings = core.sync_addons(svc, lambda _m: None)
    assert "non firmato" in warnings[0] and "ESR" in warnings[1]
