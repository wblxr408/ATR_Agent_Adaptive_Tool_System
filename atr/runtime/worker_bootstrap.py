"""Isolated interpreter entry point. No site packages or application services."""

from __future__ import annotations

import contextlib
import io
import sys
from types import CodeType
from typing import Any

if __name__ == "__main__":
    # -I removes the project root. Load only the host's stdlib-only framing module.
    sys.path.insert(0, sys.argv.pop(1))
    from atr.runtime.worker_protocol import ProtocolError, read_frame, write_frame
    sys.path.pop(0)


class OutputLimit(BaseException):
    pass


class Capture(io.StringIO):
    def __init__(self, remaining: list[int]) -> None:
        super().__init__()
        self.remaining = remaining
        self.tail = b""

    def write(self, text: str, /) -> int:
        left = self.remaining[0]
        encoded = text[:left + 1].encode("utf-8")
        if len(encoded) > left:
            self.tail = encoded[:left]
            self.remaining[0] = 0
            raise OutputLimit
        self.remaining[0] -= len(encoded)
        return super().write(text)

    def payload(self) -> str:
        return (self.getvalue().encode() + self.tail).hex()


def execute(code: CodeType, request: dict[str, Any]) -> dict[str, Any]:
    limit = request["limit"]
    if type(limit) is not int or not 0 < limit <= 16_777_216:
        raise ProtocolError()
    remaining = [limit]
    stdout, stderr = Capture(remaining), Capture(remaining)
    error = None
    previous = sys.stdin
    try:
        sys.stdin = io.StringIO(request["stdin"])
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                exec(code, {})
            except Exception as exc:
                error = "native_exit"
                print(type(exc).__name__, str(exc), sep=": ", file=stderr)
    except OutputLimit:
        error = "output_limit"
    finally:
        sys.stdin = previous
    return {"v": 1, "id": request["id"], "exit_code": int(error is not None),
            "error": error, "stdout": stdout.payload(), "stderr": stderr.payload()}


def main() -> None:
    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    init = read_frame(reader)
    if init.get("op") != "init":
        raise ProtocolError()
    code = compile(init["source"], "main.py", "exec", dont_inherit=True)
    write_frame(writer, {"v": 1, "id": init["id"], "ready": True})
    while True:
        request = read_frame(reader)
        if request.get("op") != "execute":
            raise ProtocolError()
        result = execute(code, request)
        write_frame(writer, result)
        if result["error"]:
            return
        del request, result


if __name__ == "__main__":
    main()
