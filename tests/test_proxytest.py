"""Prova del proxy contro server locali che parlano davvero i protocolli.

Il modulo si usa come `pt.…`: importando `test_proxy` per nome, pytest la
scambierebbe per un test.
"""
import datetime
import socket
import ssl
import threading

import pytest

from stream_launcher import proxytest as pt
from stream_launcher.core import Proxy

x509 = pytest.importorskip("cryptography.x509")

GEO = b'HTTP/1.0 200 OK\r\nContent-Length: 73\r\n\r\n' + \
      b'{"ip": "1.2.3.4", "country": "US", "city": "New York", "org": "AS1 ACME."}'.ljust(73)
REAL_CONNECT = socket.create_connection


@pytest.fixture(scope="session")
def certificate(tmp_path_factory):
    """Certificato autofirmato per i server locali."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    hosts = ["localhost", pt.GEO_HOST, "www.demo.it"]
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in hosts]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, True, False, False, False), True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .sign(key, hashes.SHA256()))
    path = tmp_path_factory.mktemp("tls") / "cert.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return path


@pytest.fixture
def serve(monkeypatch):
    """Server TCP locale per una sequenza di connessioni; ogni connessione esegue `handler(sock)`."""
    servers, threads = [], []

    def start(*handlers) -> int:
        server = socket.create_server(("127.0.0.1", 0))
        servers.append(server)

        def loop():
            for handler in handlers:
                conn, _ = server.accept()
                with conn:
                    conn.settimeout(5)
                    try:
                        handler(conn)
                    except (OSError, pt.ProxyTestError):
                        pass  # il client ha chiuso per primo: è il caso in prova

        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        threads.append(thread)
        return server.getsockname()[1]

    def local_only(address, timeout=None):
        assert address[0] in ("localhost", "127.0.0.1"), f"connessione esterna: {address}"
        return REAL_CONNECT(("127.0.0.1", address[1]), timeout=timeout)

    monkeypatch.setattr(socket, "create_connection", local_only)
    yield start
    for thread in threads:
        thread.join(5)
    for server in servers:
        server.close()


def recv(sock, n):
    return pt._recv_exact(sock, n)


def http_head(sock) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        data += sock.recv(4096)
    return data


def website(certificate, response: bytes):
    """Il sito in fondo al tunnel: TLS, legge la richiesta, risponde."""

    def handler(sock):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certificate)
        with ctx.wrap_socket(sock, server_side=True) as tls:
            http_head(tls)
            tls.sendall(response)

    return handler


def connect_proxy(then, seen=None, reply=b"HTTP/1.1 200 OK\r\n\r\n"):
    def handler(sock):
        head = http_head(sock)
        if seen is not None:
            seen.append(head.decode())
        sock.sendall(reply)
        then(sock)

    return handler


def nothing(_sock):
    pass


@pytest.fixture
def trusted(certificate, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    return certificate


# --- prova completa


def test_full_test_through_http_proxy(serve, trusted):
    seen = []
    port = serve(connect_proxy(website(trusted, GEO), seen),
                 connect_proxy(website(trusted, b"HTTP/1.1 302 Found\r\n\r\n"), seen))
    result = pt.test_proxy(Proxy("http", "127.0.0.1", port, "u", "p"), "https://www.demo.it/x")
    assert (result.ip, result.country, result.service_status, result.service_error) == ("1.2.3.4", "US", 302, "")
    assert seen[0].startswith("CONNECT ipinfo.io:443 ") and "Proxy-Authorization: Basic dTpw" in seen[0]
    assert "New York, US" in result.summary() and "www.demo.it risponde (HTTP 302)" in result.summary()
    assert "AS1 ACME" in result.summary()


def test_service_blocked_or_unreachable(serve, trusted):
    port = serve(connect_proxy(website(trusted, b"HTTP/1.0 200 OK\r\n\r\nnon json")),
                 connect_proxy(website(trusted, b"HTTP/1.0 403 Forbidden\r\n\r\n")))
    result = pt.test_proxy(Proxy("http", "127.0.0.1", port), "https://www.demo.it/")
    assert result.ip == "IP sconosciuto" and "403" in result.service_error
    port = serve(connect_proxy(website(trusted, b"HTTP/1.0 500 X\r\n\r\n")),
                 connect_proxy(nothing, reply=b"HTTP/1.1 502 Bad Gateway\r\n\r\n"))
    result = pt.test_proxy(Proxy("http", "127.0.0.1", port), "https://www.demo.it/")
    assert "non raggiungibile" in result.summary() and "posizione sconosciuta" in result.summary()


@pytest.mark.parametrize("error, message", [
    (socket.timeout("t"), "timeout"),
    (ConnectionResetError(104, "chiusa"), "connessione fallita: chiusa"),
])
def test_network_errors_are_readable(monkeypatch, error, message):
    def fail(*_args):
        raise error

    monkeypatch.setattr(pt, "https_get", fail)
    with pytest.raises(pt.ProxyTestError, match=message):
        pt.test_proxy(Proxy())


def test_tls_proxy(serve, trusted):
    def handler(sock):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(trusted)
        with ctx.wrap_socket(sock, server_side=True) as tls:
            connect_proxy(nothing)(tls)

    pt.open_tunnel(Proxy("https", "localhost", serve(handler)), "x.it", 443).close()


def test_untrusted_certificates(serve, certificate, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", "/dev/null")
    port = serve(website(certificate, b""))
    with pytest.raises(pt.ProxyTestError, match="TLS verso il proxy fallito"):
        pt.open_tunnel(Proxy("https", "localhost", port), "x.it", 443)
    port = serve(connect_proxy(website(certificate, b"")))
    with pytest.raises(pt.ProxyTestError, match="TLS verso www.demo.it fallito"):
        pt.https_get(Proxy("http", "localhost", port), "www.demo.it", "/")


def test_invalid_site_response(serve, trusted):
    port = serve(connect_proxy(website(trusted, b"boh")))
    with pytest.raises(pt.ProxyTestError, match="risposta non valida"):
        pt.https_get(Proxy("http", "localhost", port), "www.demo.it", "/")


# --- protocolli


def test_direct_connection(serve):
    pt.open_tunnel(Proxy(), "localhost", serve(nothing)).close()


def socks5(seen, method=2, auth=0, reply=b"\x05\x00\x00\x01" + b"\0" * 6):
    def handler(sock):
        recv(sock, recv(sock, 2)[1])
        sock.sendall(bytes([5, method]))
        if method == 2:
            user = recv(sock, recv(sock, 2)[1])
            password = recv(sock, recv(sock, 1)[0])
            seen.append((user, password))
            sock.sendall(bytes([1, auth]))
            if auth:
                return
        elif method == 0xFF:
            return
        host = recv(sock, recv(sock, 5)[4])
        seen.append((host, int.from_bytes(recv(sock, 2), "big")))
        sock.sendall(reply)

    return handler


@pytest.mark.parametrize("address", [b"\x01" + b"\0" * 4, b"\x04" + b"\0" * 16, b"\x03\x02ab"])
def test_socks5(serve, address):
    seen = []
    port = serve(socks5(seen, reply=b"\x05\x00\x00" + address + b"\0\0"))
    pt.open_tunnel(Proxy("socks5", "localhost", port, "u", "p"), "x.it", 443).close()
    assert seen == [(b"u", b"p"), (b"x.it", 443)]


@pytest.mark.parametrize("options, user, message", [
    ({"auth": 1}, "u", "utente o password errati"),
    ({"method": 0xFF}, "", "richiede credenziali"),
    ({"method": 0xFF}, "u", "metodo di autenticazione"),
    ({"method": 0, "reply": b"\x05\x05\x00\x01"}, "", "connessione rifiutata"),
    ({"method": 0, "reply": b"\x05\x63\x00\x01"}, "", "errore SOCKS5 99"),
    ({"method": 0, "reply": b""}, "", "ha chiuso la connessione"),
    ({}, "u" * 256, "troppo lunghi"),
])
def test_socks5_errors(serve, options, user, message):
    port = serve(socks5([], **options))
    with pytest.raises(pt.ProxyTestError, match=message):
        pt.open_tunnel(Proxy("socks5", "localhost", port, user), "x.it", 443)


def test_not_a_socks5_proxy(serve):
    port = serve(lambda sock: sock.sendall(b"HT"))
    with pytest.raises(pt.ProxyTestError, match="non è un proxy SOCKS5"):
        pt.open_tunnel(Proxy("socks5", "localhost", port), "x.it", 443)


@pytest.mark.parametrize("code, ok", [(0x5A, True), (0x5B, False)])
def test_socks4(serve, code, ok):
    request = b"\x04\x01\x01\xbb\0\0\0\x01u\0x.it\0"

    def handler(sock):
        assert recv(sock, len(request)) == request
        sock.sendall(bytes([0, code]) + b"\0" * 6)

    proxy = Proxy("socks4", "localhost", serve(handler), "u")
    if ok:
        pt.open_tunnel(proxy, "x.it", 443).close()
    else:
        with pytest.raises(pt.ProxyTestError, match="0x5b"):
            pt.open_tunnel(proxy, "x.it", 443)


@pytest.mark.parametrize("reply, user, message", [
    (b"HTTP/1.1 407 X\r\n\r\n", "", "richiede utente e password"),
    (b"HTTP/1.1 407 X\r\n\r\n", "u", "credenziali valide"),
    (b"HTTP/1.1 503 X\r\n\r\n", "", "rifiutato il tunnel: HTTP/1.1 503 X"),
    (b"boh", "", "ha chiuso la connessione"),
    (b"x" * 70000, "", "risposta del proxy non valida"),
])
def test_http_proxy_errors(serve, reply, user, message):
    port = serve(connect_proxy(nothing, reply=reply))
    with pytest.raises(pt.ProxyTestError, match=message):
        pt.open_tunnel(Proxy("http", "localhost", port, user), "x.it", 443)


def test_unreachable_proxy(monkeypatch, serve):
    closed = socket.create_server(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    with pytest.raises(pt.ProxyTestError, match="impossibile raggiungere localhost"):
        pt.open_tunnel(Proxy("http", "localhost", port), "x.it", 443)

    def slow(*_args, **_kwargs):
        raise socket.timeout

    monkeypatch.setattr(socket, "create_connection", slow)
    with pytest.raises(pt.ProxyTestError, match="non risponde"):
        pt.open_tunnel(Proxy("http", "localhost", port), "x.it", 443)


def test_silent_proxy(serve):
    done = threading.Event()
    port = serve(lambda _sock: done.wait(5))
    with pytest.raises(pt.ProxyTestError, match="non ha risposto in tempo"):
        pt.open_tunnel(Proxy("http", "localhost", port), "x.it", 443, timeout=0.1)
    done.set()


# --- lettura della risposta


class Stream:
    """Socket finto: restituisce i pezzi in ordine, le eccezioni le solleva."""

    def __init__(self, *chunks):
        self.chunks = list(chunks)

    def recv(self, _size):
        chunk = self.chunks.pop(0)
        if isinstance(chunk, Exception):
            raise chunk
        return chunk


def test_read_response_endings():
    head = b"HTTP/1.0 200 OK\r\n\r\n"
    assert pt._read_response(Stream(head, b"a", b"")) == head + b"a"
    assert pt._read_response(Stream(head, ssl.SSLError("eof"))) == head
    assert pt._read_response(Stream(head, socket.timeout())) == head  # il proxy non chiude il tunnel
    with pytest.raises(socket.timeout):
        pt._read_response(Stream(b"HTTP", socket.timeout()))
