"""Finestra, pagine e tray con Qt «offscreen». I dialoghi modali hanno risposte già pronte."""
import threading
import types

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtNetwork import QLocalServer  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QLineEdit, QMessageBox, QPushButton, QSystemTrayIcon,
)

from conftest import make_addon, wait_until  # noqa: E402
from stream_launcher import app, core, passwords, proxytest  # noqa: E402
from stream_launcher.core import Proxy  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication(["test"])


@pytest.fixture(autouse=True)
def gui(qapp, monkeypatch):
    # Nome diverso da quello vero: non si deve parlare con un'istanza aperta dall'utente.
    monkeypatch.setattr(app, "SERVER_NAME", "stream-launcher-test")
    monkeypatch.setattr(app, "_bridge", app._Bridge())
    before = set(threading.enumerate())
    yield
    wait_until(lambda: not [t for t in threading.enumerate() if t not in before and t.daemon])
    qapp.processEvents()
    for widget in qapp.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    qapp.processEvents()


@pytest.fixture
def win():
    return app.Window()


@pytest.fixture
def dialog(monkeypatch):
    """Compila e chiude i QDialog: `fill` riceve il dialogo, il risultato è quello di exec()."""

    def answer(fill=lambda _d: None, accept=True):
        def run(self):
            fill(self)
            return QDialog.Accepted if accept else QDialog.Rejected

        monkeypatch.setattr(QDialog, "exec", run)

    return answer


@pytest.fixture
def confirm(monkeypatch):
    asked = []

    def answer(yes=True):
        def question(_parent, title, text):
            asked.append(title + "\n" + text)
            return QMessageBox.Yes if yes else QMessageBox.No

        monkeypatch.setattr(QMessageBox, "question", question)
        return asked

    return answer


def toast(win) -> str:
    return win.statusBar().currentMessage()


def buttons(widget, text: str) -> list[QPushButton]:
    return [b for b in widget.findChildren(QPushButton) if text in b.text()]


def click(widget, text: str) -> None:
    buttons(widget, text)[0].click()


def fields(dialog) -> list[QLineEdit]:
    return dialog.findChildren(QLineEdit)


def boom(message="rotto"):
    def fail(*_args, **_kwargs):
        raise core.LauncherError(message)

    return fail


# --------------------------------------------------------------------------- elenco


def test_list(win, make_service):
    svc = make_service(proxy=Proxy("http", "h", 80))
    win.list_page.refresh()
    assert win.list_page.list.count() == 2 + 1 + 1 + len(core.list_templates())  # sezioni, servizio, personalizzato, catalogo
    win.list_page.list.itemClicked.emit(win.list_page.list.item(1))
    assert win.editor.svc == svc
    win.show_list()
    win.list_page.list.itemClicked.emit(win.list_page.list.item(2))  # riga senza servizio
    assert win.editor is None


def test_install_from_catalog(win, monkeypatch):
    monkeypatch.setattr(core, "ensure_runtime", lambda: None)
    click(win.list_page, "Installa")
    assert "motore Firefox" in toast(win) and buttons(win.list_page, "Installo…")
    wait_until(lambda: "installato" in toast(win))
    assert len(core.list_services()) == 1
    monkeypatch.setattr(core, "add_from_template", boom())
    win.list_page.install("netflix")
    wait_until(lambda: toast(win) == "Installazione non riuscita: rotto")
    assert not win.list_page.busy


def test_create_custom(win, runtime, dialog):
    def fill(d):
        name, url, _icon = fields(d)
        ok = d.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok)
        name.setText("Mia TV")
        assert not ok.isEnabled()
        url.setText("tv.it")
        assert ok.isEnabled()

    dialog(fill)
    win.list_page.create_custom()
    wait_until(lambda: "creato" in toast(win))
    assert win.editor.svc.url == "https://tv.it"


def test_create_custom_failures(win, runtime, dialog, monkeypatch):
    dialog(accept=False)
    win.list_page.create_custom()
    assert toast(win) == ""
    dialog(lambda d: fields(d)[1].setText("ftp://x"))
    win.list_page.create_custom()
    assert "non valido" in toast(win)
    monkeypatch.setattr(core, "add_custom_service", boom())
    dialog(lambda d: fields(d)[1].setText("tv.it"))
    win.list_page.create_custom()
    wait_until(lambda: toast(win) == "Creazione non riuscita: rotto")


# --------------------------------------------------------------------------- finestra


def test_launch(win, make_service, procs):
    make_service()
    core.set_pref("after_launch", "close")
    win.show()
    win.list_page.refresh()
    click(win.list_page, "Avvia")
    assert procs.spawned[0][0][-2:] == ["run", "demo"] and not win.isVisible()


def test_launch_downloads_the_runtime_first(win, procs, monkeypatch):
    def install():
        core.RUNTIME_DIR.mkdir(parents=True)
        core.firefox_binary().write_text("")

    monkeypatch.setattr(core, "ensure_runtime", install)
    win.launch("demo")
    assert "Scarico" in toast(win)
    wait_until(lambda: procs.spawned)


def test_delete(win, make_service, confirm):
    make_service()
    win.open_editor("demo")
    confirm(False)
    click(win.editor, "Elimina…")
    assert core.list_services()
    asked = confirm(True)
    click(win.editor, "Elimina…")
    wait_until(lambda: "eliminato" in toast(win))
    assert "«Demo»" in asked[0] and core.list_services() == [] and win.editor is None
    make_service()
    win.list_page.refresh()
    click(win.list_page, "Elimina")
    wait_until(lambda: not core.list_services())


def test_open_missing_service(win):
    win.open_editor("manca")
    assert "inesistente" in toast(win) and win.editor is None


def test_closing_can_quit(win, qapp, monkeypatch):
    quits = []
    monkeypatch.setattr(app, "QApplication", types.SimpleNamespace(
        instance=lambda: types.SimpleNamespace(quit=lambda: quits.append(1))))
    win.close()
    assert quits == []
    core.set_pref("close_action", "quit")
    win.close()
    assert quits == [1]


# --------------------------------------------------------------------------- scheda del servizio


@pytest.fixture
def editor(win, make_service):
    make_service(user_agent="Mio/1", proxy=Proxy("socks5", "h", 1080, "u", "p"), icon_url="https://x/i.png")
    win.open_editor("demo")
    return win.editor


def test_editor_round_trip(editor):
    assert editor._collect() == editor.svc


def test_editor_enables_only_useful_fields(editor):
    editor.proxy_type.setCurrentIndex(0)
    editor.ua.setCurrentIndex(1)
    assert not editor.proxy_host.isEnabled() and editor.ua_custom.isHidden()
    assert editor.ua_warning.isHidden() is core.IS_WIN
    assert editor._collect().proxy == Proxy() and editor._collect().user_agent == "windows"


def test_save_and_launch(win, editor, procs):
    editor.name.setText("Nuovo")
    editor.icon_url.setText("https://x/altra.png")
    click(editor, "Salva e avvia")
    wait_until(lambda: procs.spawned)
    assert core.load_service("demo").name == "Nuovo"
    assert not editor.svc.icon_path.exists()  # icona vecchia tolta, la nuova è offline


def test_save_errors(win, editor, open_profile):
    editor.name.setText("")
    click(editor, "Salva")
    assert "nome" in toast(win)
    editor.name.setText("Demo")
    open_profile(editor.svc)
    click(editor, "Salva")
    assert "riavvia il servizio" in toast(win)


def test_duplicate(win, editor, dialog):
    dialog(accept=False)
    click(editor, "Duplica…")
    assert len(core.list_services()) == 1
    dialog(lambda d: (fields(d)[0].setText("Bis"), d.findChild(QCheckBox).setChecked(True)))
    click(editor, "Duplica…")
    wait_until(lambda: toast(win) == "Creato «Bis»")
    assert win.editor.svc.id == "bis"


def test_addons(win, editor, tmp_path, monkeypatch):
    xpi = tmp_path / "a.xpi"
    xpi.write_bytes(make_addon({}))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: ("", ""))
    click(editor, "File…")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(xpi), ""))
    click(editor, "File…")
    wait_until(lambda: editor.addons == [str(xpi)])
    editor.addon_entry.setText(str(xpi))
    click(editor, "Aggiungi")  # già presente: nessun effetto
    assert editor.addon_entry.isEnabled()
    editor.addon_entry.setText("/non/esiste")
    editor.addon_entry.returnPressed.emit()
    wait_until(lambda: "Addon non valido" in toast(win))
    click(editor, "Rimuovi")  # niente di selezionato
    assert editor.addons == [str(xpi)]
    editor.addon_list.setCurrentRow(0)
    click(editor, "Rimuovi")
    assert editor.addons == []


def test_proxy_check(win, editor, monkeypatch):
    monkeypatch.setattr(proxytest, "test_proxy", lambda proxy, _url: proxytest.ProxyTestResult(ip=proxy.host))
    click(editor, "Prova connessione")
    assert not editor.test_btn.isEnabled()
    wait_until(lambda: editor.test_btn.isEnabled())
    assert "✔ Uscita da h" in editor.test_result.text()
    for error in (proxytest.ProxyTestError("giù"), OSError("giù")):
        def fail(_proxy, _url, error=error):
            raise error

        monkeypatch.setattr(proxytest, "test_proxy", fail)
        click(editor, "Prova connessione")
        wait_until(lambda: editor.test_btn.isEnabled())
        assert editor.test_result.text() == "✘ Non funziona: giù"
    editor.proxy_host.setText("")
    click(editor, "Prova connessione")
    assert "Inserisci host" in toast(win)
    editor.url.setText("")
    click(editor, "Prova connessione")
    assert "non valido" in toast(win)


# --------------------------------------------------------------------------- impostazioni


def stored(origin="https://www.netflix.com", user="io", **extra) -> dict:
    return {"origin": origin, "username": user, "password": "p", **extra}


@pytest.fixture
def settings(win, monkeypatch):
    source = passwords.Source("chromium", "Chromium", core.CONFIG_DIR, "chromium")
    monkeypatch.setattr(passwords, "default_browser", lambda: source)
    monkeypatch.setattr(passwords, "installed_browsers", lambda: [source])
    passwords.save_store({"browser": "Chromium", "updated": "2026-01-02T10:00",
                          "logins": [stored(), stored(user="tu", manual=True)]})
    win.open_settings()
    wait_until(lambda: "2 login" in win.editor.status.text())
    return win.editor


def test_settings_preferences(settings, qapp):
    settings.findChild(app.QComboBox).setCurrentIndex(1)  # tema
    assert core.get_pref("theme") == "dark" and core.THEMES["dark"]["bg"] in qapp.styleSheet()
    box = next(b for b in settings.findChildren(QCheckBox) if "Avvia con il sistema" in b.text())
    box.setChecked(True)
    wait_until(lambda: core.get_pref("autostart") == "on")


def test_settings_without_browser(win):
    win.open_settings()
    assert "Nessun browser" in win.editor.browser.currentText() and not win.editor.import_btn.isEnabled()
    wait_until(lambda: "Archivio vuoto" in win.editor.status.text())
    win.editor._show({"logins": [stored()]})
    assert win.editor.status.text() == "1 login inseriti a mano."


def test_update_runtime(win, settings, make_service, open_profile, monkeypatch):
    monkeypatch.setattr(core, "install_runtime", lambda _channel: "141.0")
    click(settings, "Scarica / aggiorna")
    wait_until(lambda: toast(win) == "Motore Firefox aggiornato")
    monkeypatch.setattr(core, "install_runtime", boom())
    click(settings, "Scarica / aggiorna")
    wait_until(lambda: toast(win) == "Aggiornamento non riuscito: rotto")
    open_profile(make_service())
    click(settings, "Scarica / aggiorna")
    assert toast(win) == "Chiudi prima: Demo"


def test_import(win, settings, monkeypatch):
    monkeypatch.setattr(passwords, "read_logins", lambda _s, _d: [stored(user="nuovo")])
    click(settings, "Importa")
    wait_until(lambda: "Archivio aggiornato da Chromium: 2 login" == toast(win))

    def locked(_s, _d):
        raise passwords.PasswordError("bloccato")

    monkeypatch.setattr(passwords, "read_logins", locked)
    click(settings, "Importa")
    wait_until(lambda: settings.status.text() == "Import non riuscito: bloccato")
    assert settings.import_btn.isEnabled()


def test_accordion(settings):
    card = settings.sections.itemAt(0).widget()
    header = next(b for b in card.findChildren(QPushButton) if b.property("kind") == "accordion")
    header.click()
    assert settings.expanded == {"Netflix"}
    header.click()
    assert settings.expanded == set()


def test_delete_logins(win, settings, confirm):
    card = settings.sections.itemAt(0).widget()
    next(b for b in card.findChildren(QCheckBox) if b.text() == "Seleziona tutti").setChecked(True)
    confirm(False)
    click(card, "Elimina selezionati (2)")
    assert len(passwords.load_store()["logins"]) == 2
    asked = confirm(True)
    click(card, "Elimina selezionati (2)")
    wait_until(lambda: toast(win) == "2 login eliminati")
    assert "io (www.netflix.com)" in asked[0] and passwords.load_store()["logins"] == []


def test_clear_store(settings, confirm):
    confirm(False)
    click(settings, "Svuota l'archivio")
    assert passwords.load_store()
    confirm(True)
    click(settings, "Svuota l'archivio")
    wait_until(lambda: "Archivio vuoto" in settings.status.text())
    assert passwords.load_store() == {}


def test_edit_login(win, settings, dialog):
    def fill(d):
        _site, user, password = fields(d)
        assert (user.text(), password.echoMode()) == ("io", QLineEdit.Password)
        d.findChild(QCheckBox).setChecked(True)
        assert password.echoMode() == QLineEdit.Normal
        password.setText("corretta")

    dialog(fill)
    click(settings, "Modifica")
    wait_until(lambda: toast(win) == "Login salvato")
    assert {x["password"] for x in passwords.load_store()["logins"]} == {"p", "corretta"}


def test_add_login(win, settings, dialog):
    dialog(accept=False)
    click(settings, "Aggiungi a mano")
    dialog()
    click(settings, "Aggiungi login")  # sito già compilato, utente vuoto
    wait_until(lambda: toast(win) == "Non salvato: servono sito, utente e password")


# --------------------------------------------------------------------------- tema, tray, istanza unica


@pytest.mark.parametrize("scheme, theme", [(Qt.ColorScheme.Light, "light"), (Qt.ColorScheme.Dark, "dark")])
def test_automatic_theme_follows_the_system(scheme, theme):
    styles = []
    fake = types.SimpleNamespace(
        styleHints=lambda: types.SimpleNamespace(colorScheme=lambda: scheme),
        setStyle=lambda _s: None, setPalette=lambda _p: None, setStyleSheet=styles.append)
    app._apply_theme(fake)
    assert core.THEMES[theme]["bg"] in styles[0]


@pytest.fixture
def controller(qapp):
    ctl = app.Controller(qapp)
    yield ctl
    ctl.tray.hide()


def labels(ctl) -> list[str]:
    return [a.text() for a in ctl.menu.actions() if a.text()]


def test_tray_menu_follows_the_services(controller, make_service):
    assert labels(controller)[0] == "Nessun servizio"
    make_service(name="A & B", proxy=Proxy("http", "h", 80))
    wait_until(lambda: labels(controller)[0] == "A && B  ·  proxy")


def test_tray_launch(controller, make_service, procs):
    make_service()
    controller.rebuild_menu()
    controller.menu.actions()[0].trigger()
    assert procs.spawned[0][0][-2:] == ["run", "demo"]


def test_tray_launch_without_runtime(controller, monkeypatch):
    monkeypatch.setattr(core, "ensure_runtime", boom())
    controller.launch("demo")
    assert controller.window.isVisible()
    wait_until(lambda: toast(controller.window) == "rotto")


def test_tray_click(controller, monkeypatch):
    controller._activated(QSystemTrayIcon.Context)
    assert controller.window is None
    monkeypatch.setattr(core, "IS_WIN", False)
    controller._activated(QSystemTrayIcon.Trigger)
    assert controller.window.isVisible()
    popups = []
    monkeypatch.setattr(core, "IS_WIN", True)
    monkeypatch.setattr(controller, "menu", types.SimpleNamespace(popup=popups.append))
    controller._activated(QSystemTrayIcon.Trigger)
    assert len(popups) == 1


def test_messages(controller, make_service):
    make_service()
    controller.handle("tray")
    assert controller.window is None
    controller.handle("settings")
    controller.handle("settings demo")
    assert controller.window.editor.svc.id == "demo"


@pytest.fixture
def single_app(qapp, monkeypatch):
    """main() crea la QApplication: nei test deve riusare quella che c'è già."""

    class Reused:
        instance = staticmethod(QApplication.instance)

        def __new__(cls, _argv):
            return qapp

    monkeypatch.setattr(app, "QApplication", Reused)


def test_second_instance_forwards_the_request(single_app):
    server = QLocalServer()
    assert server.listen(app.SERVER_NAME)
    assert app.main("settings", "demo") == 0
    conn = server.nextPendingConnection() if server.waitForNewConnection(1000)[0] else None
    wait_until(lambda: conn.bytesAvailable())
    assert bytes(conn.readAll()) == b"settings demo"
    server.close()


def test_main_loop(single_app, qapp, make_service, monkeypatch):
    make_service()
    handled, synced = [], []
    real_handle = app.Controller.handle
    monkeypatch.setattr(app.Controller, "handle", lambda self, m: (handled.append(m), real_handle(self, m)))
    monkeypatch.setattr(core, "entries_outdated", lambda: True)
    monkeypatch.setattr(core, "sync_desktop_entries", lambda: synced.append(1))

    QTimer.singleShot(0, lambda: app._forward("settings demo"))
    poll = QTimer(interval=10)
    poll.timeout.connect(lambda: len(handled) == 2 and synced and qapp.quit())
    poll.start()
    QTimer.singleShot(5000, qapp.quit)  # rete di sicurezza: il test non resta appeso
    assert app.main("tray") == 0
    assert handled == ["tray", "settings demo"] and synced == [1]
