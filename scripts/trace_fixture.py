import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from time import sleep


class ModelFixture(BaseHTTPRequestHandler):
    attempts = set()
    lock = Lock()

    def send(self, status, data, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self.send(200, b'{"data":[{"id":"trace-fixture"}]}')

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        question = next(message["content"] for message in reversed(payload["messages"]) if message["role"] == "user")
        if question.startswith("trace-timeout"):
            sleep(4)
        if question.startswith("trace-retry") and not payload.get("stream"):
            with self.lock:
                if question not in self.attempts:
                    self.attempts.add(question)
                    self.send(503, b'{"error":{"message":"controlled failure"}}')
                    return
        usage = {"prompt_tokens": 12, "completion_tokens": 3}
        if payload.get("stream"):
            chunks = [
                {"choices": [{"delta": {"content": "Fixture response."}, "finish_reason": None}]},
                {"choices": [], "usage": usage},
            ]
            data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            self.send(200, data.encode(), "text/event-stream")
        else:
            self.send(200, json.dumps({
                "choices": [{"message": {"content": "", "tool_calls": []}}], "usage": usage,
            }).encode())


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8765), ModelFixture).serve_forever()
