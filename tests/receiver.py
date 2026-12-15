"""One local HTTPS endpoint. Compare two consumer strategies on the same bytes."""

import hashlib
import sqlite3
import ssl
import subprocess
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread


@contextmanager
def lost_response_receiver(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript("""
        CREATE TABLE requests(delivery TEXT, digest TEXT);
        CREATE TABLE inbox(delivery TEXT PRIMARY KEY);
        CREATE TABLE totals(naive INTEGER, protected INTEGER);
        INSERT INTO totals VALUES (0, 0);
    """)

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            delivery = self.headers["X-Webhook-Id"]
            with db:
                db.execute(
                    "INSERT INTO requests VALUES (?,?)",
                    (delivery, hashlib.sha256(body).hexdigest()),
                )
                db.execute("UPDATE totals SET naive = naive + 1")
                inserted = db.execute(
                    "INSERT OR IGNORE INTO inbox VALUES (?)", (delivery,)
                ).rowcount
                if inserted:
                    db.execute("UPDATE totals SET protected = protected + 1")
            # Commit precedes the disconnect. Never send a status line on attempt 1.
            if db.execute("SELECT naive FROM totals").fetchone()[0] == 1:
                self.close_connection = True
                return
            self.send_response(204)
            self.end_headers()

    try:
        with HTTPServer(("127.0.0.1", 0), Receiver) as server:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"https://127.0.0.1:{server.server_port}/event", cert, db
            finally:
                server.shutdown()
                thread.join()
    finally:
        db.close()
