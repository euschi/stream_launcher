"""Menu interattivo nel terminale."""
import pytest

from stream_launcher import core, menu
from stream_launcher.core import Service


@pytest.fixture
def session(monkeypatch):
    """Esegue il menu con risposte già scritte; finite le risposte, EOF (Ctrl+D)."""
    launched = []

    def run(*answers):
        it = iter(answers)

        def ask(_prompt):
            try:
                return next(it)
            except StopIteration:
                raise EOFError from None

        menu.run(ask, launched.append)
        assert next(it, None) is None, "il menu è uscito prima di leggere tutte le risposte"
        return launched

    return run


def test_pick():
    items = [Service("netflix", "Netflix", "u"), Service("netflix-usa", "Netflix USA", "u"), Service("rai", "RaiPlay", "u")]
    picked = {a: (s.id if (s := menu.pick(items, a)) else None) for a in ("", "1", "9", "netflix", "usa", "net", "boh")}
    assert picked == {"": None, "1": "netflix", "9": None, "netflix": "netflix", "usa": "netflix-usa", "net": None, "boh": None}


def test_launch_by_name_after_mistakes(session, make_service, capsys):
    make_service(proxy=core.Proxy("http", "h", 80))
    assert session("", "boh", "dem") == ["demo"]
    out = capsys.readouterr().out
    assert "HTTP h:80" in out and "Nessun servizio corrisponde a «boh»" in out and "Avvio «Demo»" in out


@pytest.mark.parametrize("answers", [("q",), (), ("a",), ("n",)])
def test_quit_and_eof(session, answers, capsys):
    assert session(*answers) == []
    assert "Nessun servizio installato" in capsys.readouterr().out


def test_install_from_catalog(session, monkeypatch, capsys):
    monkeypatch.setattr(core, "ensure_runtime", lambda: None)
    session("a", "inesistente", "netflix", "a", "", "q")
    assert [s.id for s in core.list_services()] == ["netflix"]
    out = capsys.readouterr().out
    assert "scarico il motore Firefox" in out and "Installato «Netflix»" in out


def test_everything_installed(session, monkeypatch, capsys):
    monkeypatch.setattr(core, "list_templates", lambda: [])
    session("a", "q")
    assert "già installati" in capsys.readouterr().out


def test_custom_service(session, monkeypatch, capsys):
    monkeypatch.setattr(core, "ensure_runtime", lambda: None)
    session("n", "", "n", "Nome", "", "n", "Mia TV", "tv.it", "ftp://x", "n", "Mia TV", "tv.it", "socks5://h:1080", "q")
    assert core.load_service("mia-tv").proxy == core.Proxy("socks5", "h", 1080)
    out = capsys.readouterr().out
    assert "Errore: Tipo di proxy" in out and "Creato «Mia TV»" in out
