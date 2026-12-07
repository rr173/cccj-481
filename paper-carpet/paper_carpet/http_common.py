"""Small JSON-over-HTTP helpers using only the Python standard library."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable


class HttpError(RuntimeError):
    def __init__(self, status: int, message: str, body: Any = None):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.body = body


def http_request(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 15.0,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    data = None
    req_headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json; charset=utf-8"
    if headers:
        req_headers.update(headers)
    request = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    except OSError as exc:
        raise HttpError(0, f"cannot reach {url}: {exc}") from exc

    text = raw.decode("utf-8", errors="replace")
    try:
        body = json.loads(text) if text else None
    except json.JSONDecodeError:
        body = {"raw": text}
    if status >= 400:
        message = body.get("error") if isinstance(body, dict) else text
        raise HttpError(status, str(message or text), body)
    return status, body


class JsonHandler(BaseHTTPRequestHandler):
    server_version = "PaperCarpet/1.0"
    service: Any = None

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep scenario output readable; failures are still returned as JSON.
        return

    def _send_json(self, status: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise ValueError("request JSON must be an object")
        return value

    def handle_one_request(self) -> None:  # type: ignore[override]
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            payload = self._read_json() if method in {"POST", "PUT", "PATCH"} else {}
            status, body = self.service.handle(method, self.path, payload)
            self._send_json(status, body)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        except KeyError as exc:
            self._send_json(404, {"ok": False, "error": f"missing resource/field: {exc}"})
        except HttpError as exc:
            self._send_json(exc.status or 502, {"ok": False, "error": str(exc), "body": exc.body})
        except Exception as exc:  # noqa: BLE001 - API boundary must return JSON
            self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})


def serve(service_factory: Callable[[], Any], host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundJsonHandler", (JsonHandler,), {"service": service_factory()})
    server = ThreadingHTTPServer((host, port), handler)
    return server
