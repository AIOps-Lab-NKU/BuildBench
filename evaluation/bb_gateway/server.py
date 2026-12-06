"""Private HTTP-over-Unix-socket gateway. No public listener or admin routes."""
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
import threading
from .core import GatewayError, encode


def read_body(handler, limit):
    if handler.headers.get("Transfer-Encoding"):
        raise GatewayError(400, "unsupported_transfer_encoding", "Send a bounded Content-Length request")
    lengths = handler.headers.get_all("Content-Length", [])
    if len(lengths) != 1 or not lengths[0].isdigit():
        raise GatewayError(411, "content_length_required", "One Content-Length header required")
    length = int(lengths[0])
    if not 0 < length <= limit:
        raise GatewayError(413, "request_too_large", "Request body size exceeds policy")
    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise GatewayError(400, "incomplete_body", "Incomplete request")
    return raw


class QuietHandler(BaseHTTPRequestHandler):
    # EOF-delimited SSE avoids chunk-protocol conversion and holds no histories.
    protocol_version = "HTTP/1.0"
    server_version = "BuildBenchGatewayMVP"
    sys_version = ""
    def setup(self):
        super().setup()
        self.connection.settimeout(10)
    def log_message(self, *args):
        pass
    def json_reply(self, status, value):
        raw = encode(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)


class GatewayHandler(QuietHandler):
    def do_GET(self):
        try:
            self.server.gateway.session.authenticate(self.headers.get("Authorization"))
            if self.path != "/v1/models":
                raise GatewayError(404, "route_not_found", "Route unavailable")
            self.json_reply(200, {"object": "list", "data": [{"id": self.server.gateway.policy.model_alias, "object": "model", "owned_by": "buildbench"}]})
        except GatewayError as exc:
            self.json_reply(exc.status, exc.body())

    def do_POST(self):
        call, sent = None, False
        try:
            gateway = self.server.gateway
            gateway.session.authenticate(self.headers.get("Authorization"))
            if self.path not in ("/v1/chat/completions", "/v1/responses", '/v1/agent-start'):
                raise GatewayError(404, "route_not_found", "Route unavailable")
            if self.headers.get_content_type() != "application/json":
                raise GatewayError(415, "json_required", "Use application/json")
            raw = read_body(self, gateway.policy.max_body_bytes)
            try:
                body = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
            except (ValueError, UnicodeError):
                raise GatewayError(400, "invalid_json", "Invalid JSON") from None
            if self.path == '/v1/agent-start':
                begin = getattr(gateway.session, 'begin_agent', None)
                if begin is None or body != {}:
                    raise GatewayError(404, 'route_not_found', 'Route unavailable')
                try:
                    begin()
                except (ValueError, FileExistsError):
                    raise GatewayError(409, 'agent_already_started', 'Agent runtime clock cannot be reset') from None
                self.json_reply(200, {'started': True})
                return
            call = gateway.start(self.path, body, self.headers.get("Authorization"))
            if not call.streaming:
                content = b"".join(call.chunks())
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                sent = True
                self.wfile.write(content)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                sent = True
                for chunk in call.chunks():
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except GatewayError as exc:
            if not sent:
                self.json_reply(exc.status, exc.body())
        except Exception:
            if not sent:
                self.json_reply(502, GatewayError(502, "gateway_failed", "Generation could not complete").body())
        finally:
            if call:
                call.close()
            self.close_connection = True


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(*args, **kwargs)
    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise
    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()
    def handle_error(self, request, client_address):
        # Never print HTTP payloads/credentials/exception tracebacks.
        pass


class UnixGateway:
    def __init__(self, gateway, socket_path):
        self.gateway = gateway
        self.path = Path(socket_path)
        self.server = self.thread = None
        self.identity = None
    def __enter__(self):
        parent = self.path.parent.stat()
        if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError("Socket parent must be organizer-owned mode 0700")
        if os.path.lexists(self.path):
            raise ValueError("Refusing to overwrite existing socket path")
        self.server = UnixServer(str(self.path), GatewayHandler)
        self.server.gateway = self.gateway
        self.path.chmod(0o600)
        info = self.path.stat()
        self.identity = (info.st_dev, info.st_ino)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self
    def __exit__(self, *args):
        self.gateway.session.revoke()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        if self.path.exists():
            info = self.path.stat()
            if (info.st_dev, info.st_ino) == self.identity:
                self.path.unlink()
