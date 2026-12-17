"""Serve a local page that runs one question and shows every pipeline stage.

    .venv/bin/python -m demo.trace_ui                  # uses .env
    .venv/bin/python -m demo.trace_ui --env .env.demo  # e.g. the Ollama adapter

Binds to 127.0.0.1 only. Stdlib server, no extra dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from dotenv import load_dotenv

PAGE = Path(__file__).with_name("trace_ui.html")
# Hand-written reference plans for docs/questions-examples.md, used by Manual mode.
EXAMPLE_PLANS = Path(__file__).with_name("example_plans.json")
MAX_BODY = 64_000


def make_handler():
    # Imported here so an --env file is loaded before agents.llm reads the environment.
    from agents.usage_run import example_questions
    from demo.trace import MODES, trace

    plans = json.loads(EXAMPLE_PLANS.read_text())
    info = {
        "examples": [{"question": q, "plan": plans.get(q)} for q in example_questions()],
        "modes": list(MODES),
        "default_mode": os.environ.get("LLM_MODE", "mock").lower(),
        "endpoint": os.environ.get("LLM_BASE_URL"),
        "model": os.environ.get("LLM_MODEL") or "auto-discover",
    }

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict) -> None:
            self._send(status, json.dumps(payload, default=str).encode(), "application/json")

        def do_GET(self) -> None:
            if self.path in {"/", "/index.html"}:
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/info":
                self._json(200, info)
            else:
                self._json(404, {"error": "not found"})

        def do_HEAD(self) -> None:
            self.send_response(200 if self.path in {"/", "/index.html"} else 404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path != "/api/trace":
                self._json(404, {"error": "not found"})
                return
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= MAX_BODY:
                self._json(400, {"error": "bad request size"})
                return
            try:
                req = json.loads(self.rfile.read(size))
                mode = req.get("mode", "mock")
                if mode not in MODES:
                    raise ValueError(f"mode must be one of {list(MODES)}")
                result = trace(str(req.get("question", "")), mode, req.get("plan"))
            except (ValueError, TypeError, AttributeError) as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, result)

        def log_message(self, fmt: str, *args) -> None:
            print(f"trace_ui: {fmt % args}", file=sys.stderr)

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--env", type=Path, help="env file to load instead of .env")
    args = ap.parse_args()
    if args.env:
        load_dotenv(args.env, override=True)
    server = HTTPServer(("127.0.0.1", args.port), make_handler())
    print(f"Agent trace UI: http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
