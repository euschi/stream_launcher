"""Password dei browser su Linux: decifratura, lettura dei login, archivio."""
import json
import sqlite3
import stat
import subprocess

import pytest

from conftest import ROOT
from stream_launcher import passwords
from stream_launcher.passwords import PasswordError, Source

ciphers = pytest.importorskip("cryptography.hazmat.primitives.ciphers")

NETFLIX = "https://www.netflix.com"


def encrypt(prefix: bytes, secret: bytes, text: str) -> bytes:
    data = text.encode()
    pad = 16 - len(data) % 16
    enc = ciphers.Cipher(ciphers.algorithms.AES(passwords._derive(secret)), ciphers.modes.CBC(b" " * 16)).encryptor()
    return prefix + enc.update(data + bytes([pad]) * pad) + enc.finalize()


def login(origin=NETFLIX, user="io", password="p", **extra) -> dict:
    return {"origin": origin, "username": user, "password": password, **extra}


@pytest.fixture
def chrome(procs):
    """Profilo di Chrome con la chiave nel portachiavi; ritorna (sorgente, scrittura dei login)."""
    procs.keyring[("application", "chrome")] = b"chiave"
    source = passwords._source("google-chrome")
    source.profile_dir.mkdir(parents=True)

    def write(*rows, db="Login Data"):
        con = sqlite3.connect(source.profile_dir / db)
        con.execute("CREATE TABLE logins (origin_url, action_url, username_element, username_value, password_element, "
                    "password_value, signon_realm, blacklisted_by_user)")
        for origin, user, blob, *rest in rows:
            con.execute("INSERT INTO logins VALUES (?,?,?,?,?,?,?,?)",
                        (origin, "", "u", user, None, blob, NETFLIX, rest[0] if rest else 0))
        con.commit()
        con.close()

    return source, write


# --- browser


def test_default_browser(procs, monkeypatch):
    procs.default_browser = "google-chrome.desktop"
    source = passwords.default_browser()
    assert (source.name, source.profile_dir) == ("Google Chrome", ROOT / "home/.config/google-chrome/Default")
    procs.default_browser = "firefox.desktop"
    assert passwords.default_browser() is None
    procs.errors["xdg-settings"] = FileNotFoundError("xdg-settings")
    assert passwords.default_browser() is None
    monkeypatch.setenv("STREAM_LAUNCHER_PASSWORD_BROWSER", "brave-browser")
    assert passwords.default_browser().name == "Brave"


def test_installed_browsers(chrome):
    assert [b.desktop_id for b in passwords.installed_browsers()] == ["google-chrome"]


# --- decifratura


def test_aes_fips197_vector():
    key = bytes(range(16))
    block = bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")
    plain = bytes.fromhex("00112233445566778899aabbccddeeff")
    assert passwords._decrypt_block(block, passwords._round_keys(key)) == plain


def test_aes_errors():
    with pytest.raises(PasswordError, match="lunghezza"):
        passwords.aes128_cbc_decrypt(b"k" * 16, b" " * 16, b"corto")
    with pytest.raises(PasswordError, match="errata"):
        passwords.aes128_cbc_decrypt(b"k" * 16, b" " * 16, b"x" * 16)


def test_chrome_decryptor(chrome, procs):
    source, _ = chrome
    d = passwords.ChromeDecryptor(source)
    long_password = "pàssword lunga più di un blocco"
    assert d.decrypt(encrypt(b"v10", b"peanuts", "a")) == "a"
    assert d.decrypt(encrypt(b"v11", b"chiave", long_password)) == long_password
    with pytest.raises(PasswordError, match="schema"):
        d.decrypt(b"v99xxx")
    procs.errors["secret-tool"] = subprocess.TimeoutExpired("secret-tool", 15)
    d = passwords.ChromeDecryptor(source)
    assert "non trovata nel portachiavi" in d.problem
    with pytest.raises(PasswordError, match="portachiavi"):
        d.decrypt(b"v11xxx")


# --- lettura dei login


def test_read_logins(chrome):
    source, write = chrome
    blob = encrypt(b"v11", b"chiave", "locale")
    write((NETFLIX + "/login", "io", encrypt(b"v11", b"chiave", "account")), db="Login Data For Account")
    write(
        (NETFLIX + "/login", "io", blob),  # doppione: vince l'account
        ("android://app", "realm", blob),  # origine dal signon_realm
        ("https://www.banca.it/", "io", blob),
        (NETFLIX, "bloccato", blob, 1),
        (NETFLIX, "", blob),
        (NETFLIX, "corrotto", b"v11" + b"x" * 16),
    )
    found = passwords.read_logins(source, ["netflix.com"])
    assert {(x["origin"], x["username"], x["password"]) for x in found} == {
        (NETFLIX, "io", "account"), (NETFLIX, "realm", "locale")}
    assert found[0]["formActionOrigin"] == NETFLIX and found[0]["passwordField"] == ""
    assert passwords.read_logins(source, []) == []


def test_read_logins_explains_failures(chrome):
    source, write = chrome
    assert passwords.read_logins(source, ["netflix.com"]) == []
    write((NETFLIX, "io", b"v99"))
    with pytest.raises(PasswordError, match="schema"):
        passwords.read_logins(source, ["netflix.com"])
    (source.profile_dir / "Login Data").write_bytes(b"non un database" * 100)
    with pytest.raises(PasswordError, match="lettura di Login Data fallita"):
        passwords.read_logins(source, ["netflix.com"])


def test_locked_keyring_still_reads_v10(chrome, procs):
    source, write = chrome
    procs.keyring.clear()
    write((NETFLIX, "nuovo", encrypt(b"v11", b"chiave", "x")), db="Login Data For Account")
    with pytest.raises(PasswordError, match="portachiavi bloccato"):
        passwords.read_logins(source, ["netflix.com"])
    write((NETFLIX, "vecchio", encrypt(b"v10", b"peanuts", "x")))
    assert [x["username"] for x in passwords.read_logins(source, ["netflix.com"])] == ["vecchio"]


def test_origin_and_domains():
    assert passwords._origin("https://x.it:8443/a") == "https://x.it:8443"
    assert passwords._origin("android://x") == ""
    assert passwords.matches_domain("www.sky.it", ["sky.it"]) and not passwords.matches_domain("husky.it", ["sky.it"])
    assert passwords.domains_for("https://www.primevideo.com/x") == ["primevideo.com", "amazon.it", "amazon.com"]
    assert passwords.domains_for("http://localhost") == []


def test_stage_import(tmp_path):
    passwords.stage_import(tmp_path, [login()])
    target = tmp_path / passwords.IMPORT_FILE
    assert json.loads(target.read_text()) == [login()] and stat.S_IMODE(target.stat().st_mode) == 0o600
    passwords.stage_import(tmp_path, [])
    assert not target.exists()


# --- archivio


def test_store_in_the_keyring(procs):
    assert passwords.load_store() == {}
    passwords.save_store({"logins": [login()]})
    assert passwords.logins_for(["netflix.com"]) == [login()]
    assert passwords.logins_for(["altro.it"], {"logins": [login()]}) == []
    passwords.clear_store()
    assert passwords.load_store() == {}


def test_store_errors(procs):
    procs.returncode = 1
    with pytest.raises(PasswordError, match="portachiavi: bloccato"):
        passwords.save_store({})
    procs.errors["secret-tool"] = FileNotFoundError("secret-tool")
    with pytest.raises(PasswordError, match="serve secret-tool"):
        passwords.save_store({})
    assert passwords.load_store() == {}
    passwords.clear_store()  # senza portachiavi non c'è niente da svuotare


def test_import_keeps_manual_changes(monkeypatch):
    source = Source("x", "Browser", ROOT, "")
    monkeypatch.setattr(passwords, "read_logins", lambda _s, _d: [login(), login(user="tu")])
    assert len(passwords.import_logins(source, ["netflix.com"])["logins"]) == 2
    key = [NETFLIX, "io"]
    passwords.edit_login(passwords.load_store(), key, "www.netflix.com", "io", "corretta")
    passwords.delete_logins(passwords.load_store(), [[NETFLIX, "tu"]])
    store = passwords.import_logins(source, ["netflix.com"])
    assert [(x["username"], x["password"]) for x in store["logins"]] == [("io", "corretta")]


def test_edit_login():
    store = passwords.edit_login({}, None, "x.it", "io", "p")
    assert store["browser"] == "inserimento manuale" and store["logins"][0]["formActionOrigin"] == "https://x.it"
    store = passwords.edit_login(store, ["https://x.it", "io"], "https://y.it", "io", "p")
    assert store["removed"] == [["https://x.it", "io"]]  # il reimport non deve riportarla
    with pytest.raises(PasswordError, match="esiste già"):
        passwords.edit_login(store, None, "y.it", "io", "altra")
    with pytest.raises(PasswordError, match="servono"):
        passwords.edit_login(store, None, "", "io", "p")
