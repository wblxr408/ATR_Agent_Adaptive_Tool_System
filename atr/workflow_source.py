"""Local host adapter for the two approved pilot workflow stages."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Literal, cast

from atr.models import Json
from atr.native import NativeSession


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--operation")
    parser.add_argument("--stage", choices=["figure", "presentation"], required=True)
    parser.add_argument("--version", default="v1")
    args = parser.parse_args()
    stage = cast(Literal["figure", "presentation"], args.stage)
    result: Json = {"status": "succeeded"}
    with NativeSession(args.home, client="pi", project_key="atr-pilot") as session:
        skill = session.workflow_skill(stage, args.version)
        if skill is None:
            print('{"status":"failed","error":"skill_not_approved"}')
            return 2
        if stage == "figure":
            if not args.operation:
                parser.error("the figure stage requires --operation")
            raw = sys.stdin.buffer.read(65537)
            if len(raw) > 65536:
                print('{"status":"failed","error":"input_limit"}')
                return 2
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                print('{"status":"failed","error":"invalid_utf8"}')
                return 2
            result = session.prepare_figure_source(text, args.operation)
    # The desktop needs the run evidence and dimensions. Source rows stay local.
    result.pop("rows", None)
    result["skill"] = {key: skill[key] for key in ("id", "version", "body")}
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["status"] == "succeeded" else 2


if __name__ == "__main__":
    raise SystemExit(main())
