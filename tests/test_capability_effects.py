from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from atr.adapters import AdapterResponse
from atr.control.authority import BehaviorRule, ResourceScope, TrustedCase
from atr.errors import ATRError
from atr.models import Check, Cost, ExecuteRequest, Manifest, Permissions, Program
from atr.policy import Policy
from atr.service import Runtime


class Provider:
    max_cost_usd = 0.1
    required_secrets: list[str] = []

    def __init__(self) -> None:
        self.effects: list[str] = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.lose_reply = False
        self.lookups = 0

    def call(self, inputs: dict[str, Any], **kwargs: Any) -> AdapterResponse:
        self.effects.append(inputs["item"])
        self.entered.set()
        assert self.release.wait(5)
        if self.lose_reply:
            raise ATRError("network_failed", "response lost")
        return AdapterResponse({"applied": True}, [Cost(category="external_api", amount=0.03)])

    def lookup(self, target: str, business_key: str, inputs: dict[str, Any]) -> tuple[str, int]:
        self.lookups += 1
        assert (target, business_key) == ("receiver", "business-key")
        return "receiver/receipt-1", self.effects.count(inputs["item"])


def fixture(tmp_path: Path, provider: Provider, clock):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return Runtime(
        workspace=workspace, home=tmp_path / "control", environment="offline-effect-fixture",
        clock=clock, policy=Policy(allow_external_write=True, network_capabilities=["receiver"]),
        adapters={"receiver": provider},
    )


def approved(runtime: Runtime):
    tool = Program(manifest=Manifest(
        id="test.receiver", scope="global", description="Bound effect fixture",
        kind="adapter", adapter="receiver", side_effect="external_write",
        permissions=Permissions(network=["receiver"]), output_schema={"type": "object"},
    ))
    rule = BehaviorRule(checks=[Check(expected={"applied": True})])
    runtime.control.approve_program(tool, cases=[TrustedCase(rule=rule)])
    context = runtime.control.issue_task(scope=ResourceScope(adapters=["receiver"]), ttl_seconds=60)
    request = runtime.control.authorize_operation(context, ExecuteRequest(
        root_task_id=context.root_task_id, program=tool, inputs={"item": "one"},
    ), business_key="business-key", rule=rule)
    return context, request


def delivery(runtime, context, request, action="first_delivery", receipt=None):
    return {"plan_version": "1.0.0", "capability_id": "ATR-06", "kind": "request",
            "payload": {"binding": {
                "root_task_id": context.root_task_id, "authorization_ref": request.operation_id,
                "business_key": "business-key", "input_ref": runtime.control.payload(request),
                "scope_ref": context.root_task_id,
                "artifact": {"tool_id": "test.receiver", "version": "v1"},
                "deadline": runtime.clock().isoformat(),
            }, "action": action, "effect_target_ref": "receiver", "effect_receipt_ref": receipt}}


def bound_delivery(runtime, context, request, action="first_delivery", receipt=None):
    envelope = delivery(runtime, context, request, action, receipt)
    task = runtime.control.authenticate(context)
    envelope["payload"]["binding"]["deadline"] = datetime.fromtimestamp(
        task["expires"], UTC,
    ).isoformat()
    return envelope


def test_bound_delivery_has_one_effect_across_concurrent_retries(tmp_path: Path, contract_evidence) -> None:
    provider = Provider()
    with fixture(tmp_path, provider, lambda: datetime.now(UTC)) as rt:
        context, request = approved(rt)
        first = bound_delivery(rt, context, request)
        retry = bound_delivery(rt, context, request, "retry")
        provider.release.clear()
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(rt.deliver_bound, first, request, context=context)
            try:
                assert provider.entered.wait(5)
                during = rt.deliver_bound(retry, request, context=context)["payload"]
                assert during["effect_count"] is None and not during["replay_allowed"]
            finally:
                provider.release.set()
            result = pending.result(timeout=5)["payload"]
        after = rt.deliver_bound(retry, request, context=context)["payload"]
        assert result["effect_count"] == after["effect_count"] == 1
        assert after["status"] == "deduped" and after["run_ref"] == result["run_ref"]
        assert provider.effects == ["one"]
        contract_evidence(6, retry, after, {"while_running": during, "effects": len(provider.effects)})


def test_bound_delivery_rejects_input_version_and_expired_task(tmp_path: Path, contract_evidence) -> None:
    provider = Provider()
    now = datetime.now(UTC)
    with fixture(tmp_path, provider, lambda: now) as rt:
        context, request = approved(rt)
        cap = bound_delivery(rt, context, request)
        other_version = request.program.model_copy(deep=True)
        other_version.manifest.version = "v2"
        rejected = []
        for changed in (request.model_copy(update={"inputs": {"item": "other"}}),
                        request.model_copy(update={"program": other_version})):
            response = rt.deliver_bound(cap, changed, context=context)["payload"]
            assert response["status"] == "rejected"
            rejected.append(response)
        now += timedelta(seconds=61)
        result = rt.deliver_bound(cap, request, context=context)["payload"]
        assert result["status"] == "rejected" and result["effect_count"] == 0
        assert not provider.effects
        contract_evidence(6, cap, result, {"input_and_version": rejected, "effects": len(provider.effects)})


def test_lost_response_is_reconciled_without_resending(tmp_path: Path, contract_evidence) -> None:
    provider = Provider()
    provider.lose_reply = True
    with fixture(tmp_path, provider, lambda: datetime.now(UTC)) as rt:
        context, request = approved(rt)
        first = bound_delivery(rt, context, request)
        retry = bound_delivery(rt, context, request, "retry")
        reconcile = bound_delivery(rt, context, request, "reconcile", "receiver/receipt-1")
        initial = rt.deliver_bound(first, request, context=context)["payload"]
        assert initial["status"] == "unknown_effect" and initial["effect_count"] is None
        assert rt.deliver_bound(retry, request, context=context)["payload"] == initial
        resolved = rt.deliver_bound(reconcile, request, context=context,
                                    lookup=provider.lookup)["payload"]
        assert resolved["effect_count"] == 1 and resolved["receipt_ref"] == "receiver/receipt-1"
        assert rt.deliver_bound(retry, request, context=context)["payload"] == resolved
        assert provider.lookups == 1 and provider.effects == ["one"]
        contract_evidence(6, reconcile, resolved, {
            "initial": initial, "effects": len(provider.effects), "lookups": provider.lookups,
        })
