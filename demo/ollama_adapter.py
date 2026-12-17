"""Expose a loopback endpoint for the frozen client's guided_json requests.

Translates requests to Ollama's native schema format and responses back to
chat completions. Prompts, schemas, and generated content are not rewritten.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx


def translate_request(raw: dict) -> dict:
    result = {
        "model": raw["model"],
        "messages": raw["messages"],
        "stream": False,
        "think": False,
        "options": {"temperature": raw.get("temperature", 0),
                    "num_predict": raw.get("max_tokens", 512)},
    }
    if "guided_json" in raw:
        result["format"] = raw["guided_json"]
    if "stop" in raw:
        result["options"]["stop"] = raw["stop"]
    return result


def translate_response(raw: dict) -> dict:
    prompt = raw.get("prompt_eval_count", 0)
    completion = raw.get("eval_count", 0)
    return {
        "id": "local-ollama", "object": "chat.completion", "created": 0,
        "model": raw["model"],
        "choices": [{"index": 0, "message": {
            "role": "assistant", "content": raw["message"]["content"]},
            "finish_reason": raw.get("done_reason", "stop")}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": prompt + completion},
    }


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_json(404, {"error": "Unknown route"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1_000_000:
                self.send_json(400, {"error": "Invalid request size"})
                return
            raw = json.loads(self.rfile.read(size))
            with httpx.Client(timeout=110, trust_env=False) as client:
                response = client.post("http://127.0.0.1:11434/api/chat",
                                       json=translate_request(raw))
                response.raise_for_status()
            self.send_json(200, translate_response(response.json()))
        except (ValueError, KeyError, TypeError, httpx.HTTPError) as exc:
            print(f"Ollama adapter error: {exc}", file=sys.stderr)
            self.send_json(502, {"error": "Local model request failed; see adapter log"})


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 11435), Handler)
    print("Local demo adapter: http://127.0.0.1:11435/v1", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
