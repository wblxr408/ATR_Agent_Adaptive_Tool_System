"""Operator-owned provider configuration and private, user-bound credentials."""

from __future__ import annotations

import argparse
import base64
import ctypes
import ipaddress
import json
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from atr.errors import ATRError
from atr.models import Contract


def _protect(value: bytes, *, decrypt: bool = False) -> bytes:
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    function = library.CryptUnprotectData if decrypt else library.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ATRError("credential_unavailable", "current Windows user cannot unlock credential")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes, free.restype = [ctypes.c_void_p], ctypes.c_void_p
        free(target.data)


def private_write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".atr-model-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def save_credential(path: Path, secret: str) -> None:
    if not secret or len(secret) > 8192 or any(c in secret for c in "\r\n\x00"):
        raise ATRError("invalid_credential", "credential must be a bounded single line")
    protected = _protect(secret.encode()) if os.name == "nt" else secret.encode()
    private_write(path, {"protection": "windows-dpapi-user" if os.name == "nt" else "owner-file",
                         "payload": base64.b64encode(protected).decode()})


def load_credential(path: Path) -> str:
    try:
        saved = json.loads(path.read_text(encoding="utf-8-sig"))
        raw = base64.b64decode(saved["payload"], validate=True)
        if saved["protection"] == "windows-dpapi-user" and os.name == "nt":
            raw = _protect(raw, decrypt=True)
        elif saved["protection"] != "owner-file" or os.name == "nt":
            raise ValueError("credential belongs to another host")
        elif path.stat().st_mode & 0o077:
            raise ValueError("credential is not owner-only")
        result = raw.decode()
        if not result or any(c in result for c in "\r\n\x00"):
            raise ValueError("invalid credential")
        return result
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ATRError("credential_unavailable", "private provider credential is unavailable") from exc


class ProviderConfig(Contract):
    endpoint: str = Field(max_length=2048)
    model: str = Field(min_length=1, max_length=200)
    api_key_env: str | None = None
    credential_file: str | None = None
    max_cost_usd: float = Field(default=.05, ge=0, le=10, allow_inf_nan=False)
    timeout_seconds: float = Field(default=45, gt=0, le=120, allow_inf_nan=False)
    max_output_tokens: int = Field(default=2048, ge=64, le=8192)

    @model_validator(mode="after")
    def fixed_endpoint(self) -> ProviderConfig:
        parsed = urlsplit(self.endpoint)
        if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("provider endpoint must be fixed and contain no credentials or query")
        local = False
        try:
            local = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            pass
        if not ((parsed.scheme == "https" and parsed.port in (None, 443))
                or (parsed.scheme == "http" and local)):
            raise ValueError("provider requires HTTPS or an explicit literal loopback HTTP endpoint")
        if self.credential_file and not Path(self.credential_file).is_absolute():
            raise ValueError("credential file must have an absolute host path")
        return self

    def credential(self) -> str:
        if self.api_key_env:
            secret = os.environ.get(self.api_key_env, "")
            if secret and not any(c in secret for c in "\r\n\x00"):
                return secret
        if self.credential_file:
            return load_credential(Path(self.credential_file))
        if urlsplit(self.endpoint).scheme == "http":
            return ""
        raise ATRError("model_not_configured", "provider has no host-owned credential")


class ModelConfig(Contract):
    free_skill_route: bool = False
    jev: ProviderConfig | None = None
    agnes: ProviderConfig | None = None
    max_task_cost: float = Field(default=1, ge=0, le=100, allow_inf_nan=False)
    max_total_cost: float = Field(default=5, ge=0, le=1000, allow_inf_nan=False)
    fast_confidence_threshold: float = Field(default=.8, ge=0, le=1, allow_inf_nan=False)
    candidate_ttl_seconds: int = Field(default=3600, ge=60, le=28800)
    max_concurrency: int = Field(default=1, ge=1, le=4)


def load_config(home: Path) -> ModelConfig | None:
    try:
        return ModelConfig.model_validate_json((home / "models.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ATRError("invalid_model_config", "operator model configuration is invalid") from exc


def main() -> int:
    from atr.client_install import default_native_home

    parser = argparse.ArgumentParser(description="Host-only ATR model configuration")
    parser.add_argument("--home", type=Path, default=default_native_home())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    configure = sub.add_parser("configure")
    configure.add_argument("--provider", choices=["jev", "agnes"], required=True)
    configure.add_argument("--endpoint", required=True)
    configure.add_argument("--model", required=True)
    configure.add_argument("--credential-file", type=Path)
    configure.add_argument("--key-env")
    configure.add_argument("--key-file", type=Path, help="Import a private JSON file containing api_key")
    configure.add_argument("--task-budget", type=float, default=1)
    configure.add_argument("--total-budget", type=float, default=5)
    configure.add_argument("--max-call-cost", type=float, default=.05)
    export = sub.add_parser("export-candidate", help="Export pending source for independent operator review")
    export.add_argument("candidate_id")
    export.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "export-candidate":
            from datetime import UTC, datetime

            from atr.model_cooperation import candidate_from_store
            from atr.storage import Redactor, Store

            store = Store(args.home, Redactor())
            try:
                exported = candidate_from_store(store, datetime.now(UTC).timestamp(), args.candidate_id)
                with args.output.open("x", encoding="utf-8") as stream:
                    json.dump(exported, stream, ensure_ascii=False, indent=2, allow_nan=False)
            finally:
                store.close()
            print(json.dumps({"candidate": args.candidate_id, "status": "exported", "trusted": False}))
            return 0
        config = load_config(args.home) or ModelConfig()
        if args.command == "configure":
            credential_path = args.credential_file
            if args.key_file:
                credential_path = args.home.resolve() / (args.provider + "-credential.json")
                secret = json.loads(args.key_file.read_text(encoding="utf-8-sig"))["api_key"]
                save_credential(credential_path, secret)
            provider = ProviderConfig(endpoint=args.endpoint, model=args.model,
                                      credential_file=str(credential_path.resolve()) if credential_path else None,
                                      api_key_env=args.key_env, max_cost_usd=args.max_call_cost)
            provider.credential()
            config = ModelConfig.model_validate({**config.model_dump(), args.provider: provider,
                                                  "max_task_cost": args.task_budget,
                                                  "max_total_cost": args.total_budget})
            private_write(args.home / "models.json", config.model_dump(mode="json"))
            from atr.native import NativeSession

            with NativeSession(args.home) as session:
                session.runtime.control.set_total_budget(config.max_total_cost)
        statuses: dict[str, Any] = {}
        for role, value in (("jev", config.jev), ("agnes", config.agnes)):
            status: dict[str, Any] = {"configured": value is not None, "credential_ready": False,
                                      "model": value.model if value else None}
            if value:
                try:
                    value.credential()
                    status["credential_ready"] = True
                except ATRError as exc:
                    status["error"] = exc.code
            statuses[role] = status
        print(json.dumps({"home": str(args.home), "providers": statuses,
            "task_budget_usd": config.max_task_cost, "total_budget_usd": config.max_total_cost}))
        return 0
    except (ATRError, OSError, ValueError, KeyError) as exc:
        print(json.dumps({"status": "failed", "error": exc.code if isinstance(exc, ATRError)
                          else "invalid_config"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
