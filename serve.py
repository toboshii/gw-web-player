#!/usr/bin/env python3
"""
GW Web Player - Local Dev Server
----------------------------------------
Serves static files AND handles all cross-origin networking so no browser
extension or flag is needed.

Routes:
  /cdn/...      ->  https://patching.1.arenanetworks.com/...  (manifest + chunks)
  /webgate/...  ->  https://webgate.ncplatform.net/...         (login / session)
  /account/...  ->  https://account.arena.net/...              (account mgmt)
  /ws?d=HOST:PORT  ->  raw TCP bridge over WebSocket           (game servers)
  /config          ->  JSON config served locally (accessKey from .env)

Usage:
    python3 serve.py [port]    # default 8080

Open:
    http://localhost:8080/
"""

import base64
import hashlib
import http.client
import http.server
import json
import os
import re
import select
import socket
import ssl
import struct
import sys
import threading
import urllib.parse


def _load_dotenv(path='.env'):
    env = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return env

_dotenv = _load_dotenv()
ACCESS_KEY = os.environ.get('ACCESS_KEY') or _dotenv.get('ACCESS_KEY', '')

# ── Per-thread upstream connection pool ──────────────────────────────────────
# ThreadingHTTPServer uses one thread per browser keep-alive connection.
# Storing one upstream conn per (thread, host) means 8 concurrent CDN fetches
# each reuse a single TLS session — no repeated handshake per chunk.
_tls = threading.local()
_ssl_ctx = ssl.create_default_context()

def _upstream_conn(host: str, scheme: str) -> http.client.HTTPConnection:
    """Return a reusable per-thread upstream connection, reconnecting if stale."""
    key = f"{scheme}:{host}"
    if not hasattr(_tls, "conns"):
        _tls.conns = {}
    conn = _tls.conns.get(key)
    # If connection object exists but the socket is gone, replace it
    if conn is not None:
        try:
            conn.sock  # raises AttributeError if already closed
        except AttributeError:
            conn = None
    if conn is None:
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, context=_ssl_ctx, timeout=30)
        else:
            conn = http.client.HTTPConnection(host, timeout=30)
        _tls.conns[key] = conn
    return conn

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080

# ── HTTP proxy routes ────────────────────────────────────────────────────────
# path prefix  ->  (upstream host, scheme)
PROXY_ROUTES = {
    "/cdn":     ("patching.1.arenanetworks.com", "https"),
    "/webgate": ("webgate.ncplatform.net",        "https"),
    "/account": ("account.arena.net",             "https"),
}

# Extra headers injected per upstream host
INJECT_HEADERS = {
    "patching.1.arenanetworks.com": {"X-Access-Key": ACCESS_KEY},
}

# Headers NOT forwarded to upstream
HOP_BY_HOP = frozenset([
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
    "host", "origin", "referer",
])

# Headers NOT returned to browser
DROP_RESPONSE = frozenset([
    "connection", "keep-alive", "transfer-encoding", "upgrade",
    "strict-transport-security",
])

# ── WebSocket constants ──────────────────────────────────────────────────────
_WS_MAGIC  = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_OP_CONT   = 0x0
_OP_TEXT   = 0x1
_OP_BINARY = 0x2
_OP_CLOSE  = 0x8
_OP_PING   = 0x9
_OP_PONG   = 0xA

CHUNK = 65536  # TCP read size


# ── Minimal WebSocket framing (server side, no deps) ────────────────────────

def _ws_accept(key: str) -> str:
    digest = hashlib.sha1((key + _WS_MAGIC).encode()).digest()
    return base64.b64encode(digest).decode()


def _recv_exact(sock, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket closed mid-frame")
        buf += chunk
    return buf


def _ws_recv_frame(sock):
    """Read one complete WebSocket frame. Returns (opcode, payload_bytes)."""
    b0, b1 = _recv_exact(sock, 2)
    # b0: FIN(1) RSV(3) OPCODE(4)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack(">H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack(">Q", _recv_exact(sock, 8))[0]
    mask_key = _recv_exact(sock, 4) if masked else None
    payload  = bytearray(_recv_exact(sock, length))
    if mask_key:
        mk = struct.unpack(">Q", mask_key * 2)[0]   # 8-byte repeated mask
        i = 0
        n = len(payload)
        while i + 8 <= n:
            word = struct.unpack_from(">Q", payload, i)[0]
            struct.pack_into(">Q", payload, i, word ^ mk)
            i += 8
        while i < n:                                 # tail (0–7 bytes)
            payload[i] ^= mask_key[i % 4]
            i += 1
    return opcode, bytes(payload)


def _ws_send_frame(sock, opcode: int, data: bytes):
    """Send one unmasked WebSocket frame (server → client)."""
    hdr = bytearray()
    hdr.append(0x80 | opcode)          # FIN + opcode
    n = len(data)
    if n < 126:
        hdr.append(n)
    elif n < 65536:
        hdr.append(126)
        hdr += struct.pack(">H", n)
    else:
        hdr.append(127)
        hdr += struct.pack(">Q", n)
    sock.sendall(bytes(hdr) + data)


def _ws_close(sock):
    try:
        _ws_send_frame(sock, _OP_CLOSE, b"")
    except Exception:
        pass


# ── TCP ↔ WebSocket bridge ───────────────────────────────────────────────────

def _bridge(ws_sock, tcp_sock, label: str):
    """
    Bidirectionally bridge a WebSocket connection and a raw TCP socket.
    Runs until either side closes. Blocks the calling thread.
    """
    def tcp_to_ws():
        try:
            while True:
                data = tcp_sock.recv(CHUNK)
                if not data:
                    break
                _ws_send_frame(ws_sock, _OP_BINARY, data)
        except Exception:
            pass
        finally:
            _ws_close(ws_sock)
            try: tcp_sock.close()
            except Exception: pass

    t = threading.Thread(target=tcp_to_ws, daemon=True)
    t.start()

    try:
        while True:
            opcode, payload = _ws_recv_frame(ws_sock)
            if opcode == _OP_CLOSE:
                break
            elif opcode == _OP_PING:
                _ws_send_frame(ws_sock, _OP_PONG, payload)
            elif opcode in (_OP_TEXT, _OP_BINARY, _OP_CONT):
                if payload:
                    tcp_sock.sendall(payload)
    except Exception:
        pass
    finally:
        try: tcp_sock.close()
        except Exception: pass
        try: ws_sock.close()
        except Exception: pass

    t.join(timeout=5)


# ── Request handler ──────────────────────────────────────────────────────────

class GwHandler(http.server.SimpleHTTPRequestHandler):
    # WebSocket spec §4.2.2 requires the 101 response to use HTTP/1.1.
    # SimpleHTTPRequestHandler inherits HTTP/1.0 which Chrome tolerates but
    # Firefox rejects outright.
    protocol_version = "HTTP/1.1"

    # ── Routing ─────────────────────────────────────────────────────────────
    def _proxy_target(self):
        path = self.path.split("?")[0].split("#")[0]
        for prefix, (host, scheme) in PROXY_ROUTES.items():
            if path == prefix or path.startswith(prefix + "/"):
                upstream = self.path[len(prefix):]
                if not upstream.startswith("/"):
                    upstream = "/" + upstream
                return host, scheme, upstream
        return None

    def _is_websocket(self):
        return (self.headers.get("Upgrade", "").lower() == "websocket"
                and self.path.startswith("/ws"))

    # ── Dispatch ────────────────────────────────────────────────────────────
    def do_GET(self):
        if self.path.split('?')[0] == '/config':
            self._serve_config()
        elif self._is_websocket():
            self._handle_websocket()
        elif (t := self._proxy_target()):
            self._proxy_request("GET", t)
        else:
            super().do_GET()

    def do_POST(self):
        if (t := self._proxy_target()):
            self._proxy_request("POST", t)
        else:
            self.send_error(405)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    # ── WebSocket → TCP bridge ───────────────────────────────────────────────
    def _handle_websocket(self):
        # Parse ?d=host:port
        qs     = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        dest   = qs.get("d", [None])[0]
        if not dest:
            self.send_error(400, "Missing ?d=host:port")
            return
        try:
            host, port_str = dest.rsplit(":", 1)
            port = int(port_str)
        except (ValueError, AttributeError):
            self.send_error(400, f"Bad destination: {dest!r}")
            return

        ws_key = self.headers.get("Sec-WebSocket-Key", "")
        if not ws_key:
            self.send_error(400, "Missing Sec-WebSocket-Key")
            return

        # Complete WebSocket handshake
        # close_connection must be set before end_headers so the HTTP/1.1
        # keep-alive loop doesn't try to read another request on this socket
        # after the bridge exits.
        self.close_connection = True
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade",              "websocket")
        self.send_header("Connection",           "Upgrade")
        self.send_header("Sec-WebSocket-Accept", _ws_accept(ws_key))
        self.end_headers()
        self.wfile.flush()

        self.log_message("WS  TCP %s:%d", host, port)

        # Connect to game server via raw TCP
        try:
            tcp = socket.create_connection((host, port), timeout=15)
            tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception as e:
            self.log_error("TCP connect %s:%d failed: %s", host, port, e)
            _ws_close(self.connection)
            return

        _bridge(self.connection, tcp, f"{host}:{port}")
        self.log_message("WS  closed %s:%d", host, port)

    # ── HTTP → HTTPS proxy ───────────────────────────────────────────────────
    def _proxy_request(self, method, target):
        host, scheme, upstream_path = target

        body = None
        cl = int(self.headers.get("Content-Length", 0))
        if cl:
            body = self.rfile.read(cl)

        fwd = {"Host": host}
        for k, v in self.headers.items():
            if k.lower() not in HOP_BY_HOP:
                fwd[k] = v
        fwd.update(INJECT_HEADERS.get(host, {}))

        try:
            conn = _upstream_conn(host, scheme)
            try:
                conn.request(method, upstream_path, body=body, headers=fwd)
                resp      = conn.getresponse()
                resp_body = resp.read()
            except Exception:
                # Connection may have been closed by the server between requests.
                # Close it, force a reconnect, and retry once.
                try: conn.close()
                except Exception: pass
                _tls.conns.pop(f"{scheme}:{host}", None)
                conn = _upstream_conn(host, scheme)
                conn.request(method, upstream_path, body=body, headers=fwd)
                resp      = conn.getresponse()
                resp_body = resp.read()
        except Exception as e:
            self.log_error("Proxy error %s://%s%s : %s", scheme, host, upstream_path, e)
            self.send_error(502, f"Proxy error: {e}")
            return

        self.send_response(resp.status)
        for k, v in resp.getheaders():
            # Drop content-length too — we always set it ourselves below so the
            # HTTP/1.1 keep-alive connection knows exactly when the body ends.
            if k.lower() not in DROP_RESPONSE and k.lower() != "content-length":
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp_body)))
        self._cors()
        self.end_headers()
        self.wfile.write(resp_body)

    # ── Config endpoint ──────────────────────────────────────────────────────
    def _serve_config(self):
        body = json.dumps({"accessKey": ACCESS_KEY}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    # ── CORS ─────────────────────────────────────────────────────────────────
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin",   "*")
        self.send_header("Access-Control-Allow-Methods",  "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",  "*")
        self.send_header("Access-Control-Expose-Headers", "*")

    # ── Quiet logging ────────────────────────────────────────────────────────
    def log_message(self, fmt, *args):
        # Suppress per-chunk CDN fetches (64-char hex hashes) from console
        if args and isinstance(args[0], str) and re.search(r"[0-9a-f]{60}", args[0]):
            return
        super().log_message(fmt, *args)


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), GwHandler)
    print(f"Guild Wars Web Server  →  http://localhost:{PORT}/")
    print()
    print("HTTP proxy routes:")
    for prefix, (host, scheme) in PROXY_ROUTES.items():
        print(f"  /localhost:{PORT}{prefix}/  →  {scheme}://{host}/")
    print(f"  ws://localhost:{PORT}/ws?d=HOST:PORT  →  raw TCP")
    print(f"  http://localhost:{PORT}/config         →  local config (accessKey from .env)")
    print()
    print("Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
