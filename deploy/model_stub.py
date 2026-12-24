"""Stands in for the local model server: the same valid reply to every request."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TRIAGE = {
    "category": "payment_not_received",
    "priority": "medium",
    "confidence": 0.9,
    "missing_info": [],
    "summary": "Stub reply: the payment has not arrived.",
}
REPLY = json.dumps(
    {"choices": [{"message": {"content": json.dumps(TRIAGE)}, "finish_reason": "stop"}]}
).encode()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(REPLY)))
        self.end_headers()
        self.wfile.write(REPLY)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 11434), Handler).serve_forever()
