"""Run inside the isolated Agent network namespace: loopback HTTP -> UDS."""
import argparse
import http.client
from http.server import ThreadingHTTPServer
from http.server import BaseHTTPRequestHandler
import json
import math
import socket


class GatewayError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code
    def body(self):
        return {"error": {"type": "buildbench_gateway_error", "code": self.code, "message": str(self)}}


def read_body(handler, limit):
    lengths = handler.headers.get_all("Content-Length", [])
    if handler.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isdigit():
        raise GatewayError(411, "content_length_required", "Send one bounded Content-Length")
    length = int(lengths[0])
    if not 0 < length <= limit:
        raise GatewayError(413, "request_too_large", "Request body exceeds policy")
    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise GatewayError(400, "incomplete_body", "Incomplete request")
    return raw


class QuietHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "BuildBenchModelBridge"
    sys_version = ""
    def setup(self):
        super().setup()
        self.connection.settimeout(10)
    def log_message(self, *args):
        pass
    def json_reply(self, status, value):
        raw = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=60):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = str(path)
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


class BridgeHandler(QuietHandler):
    def proxy(self):
        connection, sent = None, False
        try:
            allowed = ("/v1/models",) if self.command == "GET" else ("/v1/chat/completions", "/v1/responses", '/v1/agent-start')
            if self.path not in allowed:
                raise GatewayError(404, "route_not_found", "Bridge route unavailable")
            body = read_body(self, self.server.body_limit) if self.command == "POST" else None
            connection = UnixHTTPConnection(self.server.socket_path, self.server.upstream_timeout)
            # No client-selected URL, Host, upstream credentials or headers.
            connection.request(self.command, self.path, body=body, headers={
                "Authorization": self.headers.get("Authorization", ""),
                "Content-Type": "application/json", "Accept-Encoding": "identity",
            })
            response = connection.getresponse()
            self.send_response(response.status)
            content_type = response.getheader("Content-Type", "application/json")
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            sent = True
            if "text/event-stream" in content_type:
                while True:
                    line = response.readline(262145)
                    if not line:
                        break
                    if len(line) > 262144:
                        raise ValueError("Bridge event line too large")
                    self.wfile.write(line)
                    self.wfile.flush()
            else:
                raw = response.read(8_388_609)
                if len(raw) > 8_388_608:
                    raise ValueError("Bridge response too large")
                self.wfile.write(raw)
        except GatewayError as exc:
            if not sent:
                self.json_reply(exc.status, exc.body())
        except Exception:
            if not sent:
                self.json_reply(502, GatewayError(502, "gateway_unreachable", "Private model gateway unavailable").body())
        finally:
            if connection:
                connection.close()
            self.close_connection = True
    do_POST = proxy
    do_GET = proxy


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    def handle_error(self, *args):
        pass


def make_bridge(socket_path, port=0, timeout=60, body_limit=32768):
    # Standalone in-container file: keep this bound aligned with BRIDGE_SECONDS.
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 610:
        raise ValueError('Bridge timeout must be finite and within 0..610 seconds')
    if type(body_limit) is not int or not 1 <= body_limit <= 16 * 1024 * 1024:
        raise ValueError('Bridge body limit must be within 1..16777216 bytes')
    server = BridgeServer(("127.0.0.1", port), BridgeHandler)
    server.socket_path, server.upstream_timeout, server.body_limit = str(socket_path), timeout, body_limit
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--timeout", type=float, default=60, help="Private gateway read timeout; must exceed gateway deadline")
    parser.add_argument("--body-limit", type=int, default=32768, help="Maximum HTTP request bytes; not a token quota")
    args = parser.parse_args()
    # Must run in the Agent container, never use a public host bind address.
    server = make_bridge(args.socket, args.port, timeout=args.timeout, body_limit=args.body_limit)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
