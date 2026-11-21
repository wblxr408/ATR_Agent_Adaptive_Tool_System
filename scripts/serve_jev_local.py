"""Expose the operator-pinned open Jev model through a local Choice endpoint."""

from __future__ import annotations

import argparse
import json
import runpy
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any


def serve(model_dir: Path, port: int) -> None:
    model_source = runpy.run_path(str(model_dir / "decider.py"))
    decider = model_source["Decider"].from_pretrained(str(model_dir), device="cpu")

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            self.request.settimeout(10)
            super().setup()

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            if (self.path != "/judge" or self.headers.get("Origin")
                    or self.headers.get("Host") != f"127.0.0.1:{server.server_port}"
                    or self.headers.get_content_type() != "application/json"):
                self.send_error(400)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 131_072:
                    raise ValueError("request size outside bounds")
                data = json.loads(self.rfile.read(size))
                state, questions = data["state"], data["questions"]
                if not isinstance(state, (str, dict)) or not isinstance(questions, dict) or set(questions) != {"route"}:
                    raise ValueError("expected one route question")
                question = questions["route"]
                if (not isinstance(question, dict) or question.get("type") != "choice"
                        or not isinstance(question.get("criteria"), dict) or not 1 <= len(question["criteria"]) <= 17):
                    raise ValueError("expected bounded choice criteria")
                result = decider.answer(state, questions)
                body = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
            except (TypeError, ValueError, KeyError):
                self.send_error(422)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", port), Handler) as server:
        print(json.dumps({"endpoint": f"http://127.0.0.1:{server.server_port}/judge"}), flush=True)
        server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", required=True, type=Path, help="Reviewed local snapshot containing decider.py")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    serve(args.model_dir.resolve(), args.port)


if __name__ == "__main__":
    main()
