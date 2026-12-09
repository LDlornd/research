"""One-off capture and comparison of harness requests before they reach the gateway."""

import argparse
from datetime import UTC, datetime
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from threading import Lock
from urllib.parse import urlsplit


GATEWAY = "uniapi.thingo.com.cn"
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade",
}
PRIVATE_FIELDS = {"messages", "input", "prompt"}
SECRET_FIELD = re.compile(r"authorization|api[-_]?key|access[-_]?token|secret|password", re.I)
SAMPLING_FIELDS = {"max_tokens", "reasoning_effort"}
MISSING = object()


def end_to_end(headers):
    nominated = {name.strip().lower() for key, value in headers if key.lower() == "connection"
                 for name in value.split(",")}
    return [(key, value) for key, value in headers if key.lower() not in HOP_HEADERS | nominated]


def request_summary(path, payload, headers, harness):
    credentials = set()
    for key, value in headers:
        if SECRET_FIELD.search(key) and value.strip():
            credentials.add(value.strip())
            credentials.add(value.split()[-1])

    def redact_text(value):
        for secret in sorted(credentials, key=len, reverse=True):
            value = value.replace(secret, "[redacted]")
        return value

    def clean(value):
        if isinstance(value, dict):
            return {redact_text(key): clean(item) for key, item in value.items()
                    if key.lower() not in PRIVATE_FIELDS and not SECRET_FIELD.search(key)}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return redact_text(value) if isinstance(value, str) else value

    parameters = clean({key: value for key, value in payload.items() if key != "tools"})
    if isinstance(tools := payload.get("tools"), list):
        names = []
        for tool in tools:
            if isinstance(tool, dict):
                function = tool.get("function")
                name = function.get("name") if isinstance(function, dict) else tool.get("name")
                if isinstance(name, str):
                    names.append(redact_text(name))
        parameters["tools"] = {"count": len(tools), "names": names}
    elif "tools" in payload:
        parameters["tools"] = None
    return {"time": datetime.now(UTC).isoformat(), "harness": harness, "path": redact_text(path),
            "parameters": parameters, "header_names": sorted({key.lower() for key, _ in headers})}


def serve(harness: str, output: Path, port: int):
    lock = Lock()

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            try:
                target = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", ""))
                if (target.scheme or target.netloc or target.fragment or not target.path.startswith("/v1/")
                        or self.headers.get("Transfer-Encoding") or not 0 < length <= 64 * 1024 * 1024):
                    raise ValueError
                body = self.rfile.read(length)
                payload = json.loads(body)
                if len(body) != length or not isinstance(payload, dict):
                    raise ValueError
            except (ValueError, OSError):
                self.send_error(400, "Expected a /v1/ POST with a JSON object and Content-Length")
                return

            headers = list(self.headers.items())
            summary = request_summary(target.path, payload, headers, harness)
            with lock:
                print(json.dumps(summary, ensure_ascii=True), file=log, flush=True)
            forwarded = {key: value for key, value in end_to_end(headers)
                         if key.lower() not in {"host", "content-length"}}
            upstream = http.client.HTTPSConnection(GATEWAY, timeout=180)
            try:
                upstream.request("POST", target.path + ("?" + target.query if target.query else ""),
                                 body=body, headers=forwarded)
                response = upstream.getresponse()
            except (OSError, http.client.HTTPException):
                upstream.close()
                self.send_error(502, "Gateway request failed")
                return
            try:
                self.send_response_only(response.status)
                for key, value in end_to_end(response.getheaders()):
                    self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                while chunk := response.read1(64 * 1024):
                    self.wfile.write(chunk)
            except (OSError, http.client.HTTPException):
                # A response that has already started cannot be replaced with a 502.
                self.close_connection = True
            finally:
                upstream.close()

    with ThreadingHTTPServer(("127.0.0.1", port), Proxy) as server, output.open("x", encoding="utf-8") as log:
        print(f"{harness}: http://127.0.0.1:{port}/v1 -> https://{GATEWAY}/v1; log: {output}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def read_capture(path):
    rows = []
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("parameters"), dict):
                    raise ValueError
            except ValueError as exc:
                raise ValueError(f"{path}:{number}: invalid capture row") from exc
            rows.append(row)
    if not rows:
        raise ValueError(f"{path}: no requests captured")
    return rows


def cell(value):
    return "(missing)" if value is MISSING else json.dumps(value, ensure_ascii=False, sort_keys=True).replace("|", "\\|")


def compare(left: Path, right: Path):
    left_rows, right_rows = read_capture(left), read_capture(right)
    print(f"Requests in capture order: left={len(left_rows)}, right={len(right_rows)}")
    print("| Request | Field | Left | Right |")
    print("| --- | --- | --- | --- |")
    for index in range(max(len(left_rows), len(right_rows))):
        a = left_rows[index] if index < len(left_rows) else {}
        b = right_rows[index] if index < len(right_rows) else {}
        left_params, right_params = a.get("parameters", {}), b.get("parameters", {})
        fields = {key: (a.get(key, MISSING), b.get(key, MISSING)) for key in ("path", "header_names")}
        fields.update({f"body.{key}": (left_params.get(key, MISSING), right_params.get(key, MISSING))
                       for key in left_params.keys() | right_params.keys() | SAMPLING_FIELDS})
        for field, (left_value, right_value) in sorted(fields.items()):
            left_cell, right_cell = cell(left_value), cell(right_value)
            if (left_cell != right_cell or field.startswith("body.dsh_")
                    or field.removeprefix("body.") in SAMPLING_FIELDS):
                print(f"| {index + 1} | {field.replace('|', r'\|')} | {left_cell} | {right_cell} |")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("serve", help="Forward requests and log metadata to a new JSONL file")
    capture.add_argument("--harness", choices=("dsh", "openhands"), required=True)
    capture.add_argument("--output", type=Path, required=True)
    capture.add_argument("--port", type=int, default=8080)
    diff = commands.add_parser("compare", help="Compare two JSONL captures in request order")
    diff.add_argument("left", type=Path)
    diff.add_argument("right", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "serve":
            serve(args.harness, args.output, args.port)
        else:
            compare(args.left, args.right)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
