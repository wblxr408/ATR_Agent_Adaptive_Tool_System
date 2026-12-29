from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from typing import Protocol

from atr.accounting import Ledger
from atr.capability_contract import record
from atr.contracts import output_satisfies, validate_operation_inputs
from atr.control.registry import ACTIVE, Registry
from atr.errors import ATRError
from atr.model_providers import Provider
from atr.models import Cost, Intent, Json, Manifest, Route
from atr.retrieval import HybridRetriever, RetrievalDoc, select_candidate
from atr.roi_gate import analyze_prompt_intent


class RouteModel(Protocol):
    max_cost_usd: float
    def decide(self, summary: str, matches: list[dict[str, object]]) -> tuple[str | dict[str, object], Cost]: ...


class Router:
    def __init__(self, registry: Registry, model: RouteModel | None = None,
                 ledger: Ledger | None = None) -> None:
        self.registry, self.model, self.ledger = registry, model, ledger

    def choose_skill(
        self, task: str, providers: list[Provider], public_state: Json, choices: dict[str, str],
        *, decision_state: Json, confidence: float, seconds: float, charge_call: Callable[[], None],
    ) -> Route:
        deadline = time.monotonic() + seconds
        calls = 0
        for provider in providers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            reservation = None
            submitted = settled = billed = False
            try:
                charge_call()
                if self.ledger:
                    reservation = self.ledger.reserve(task, provider.config.max_cost_usd)
                submitted = True
                calls += 1
                state = decision_state if provider.role == "jev" else public_state
                reply = provider.call(state, timeout=min(
                    remaining, provider.config.timeout_seconds, 2 if provider.role == "jev" else 6
                ), cancel=threading.Event())
                if self.ledger:
                    self.ledger.record(task, reply.cost,
                                       entry_id=reservation + ":0" if reservation else None)
                    settled = True
                billed = (reply.cost.currency == "USD" and not reply.cost.estimated
                          and reply.cost.amount is not None
                          and reply.cost.amount <= provider.config.max_cost_usd)
                valid_cost = (reply.cost.currency == "USD" and
                              (reply.cost.amount is None or
                               reply.cost.amount <= provider.config.max_cost_usd))
                self.registry.store.emit("skill_route_usage", self.registry.clock(), task=task,
                                         tier=provider.role, cost=reply.cost.model_dump())
                value = reply.output
                if (reply.error or not valid_cost or time.monotonic() > deadline
                        or not isinstance(value, dict)):
                    continue
                if provider.role == "jev" and (
                    type(value.get("confidence")) not in (int, float)
                    or not confidence <= value["confidence"] <= 1
                ):
                    continue
                choice = value.get("choice")
                if choice == "__direct__":
                    return Route(decision="DIRECT", reason=provider.role, model_calls=calls)
                if isinstance(choice, str) and choice in choices:
                    return Route(decision="REUSE", selected=choices[choice],
                                 reason=provider.role, model_calls=calls)
            except (ATRError, OSError, ValueError, TimeoutError):
                if not submitted:
                    break
            finally:
                if reservation and self.ledger:
                    if submitted and not settled:
                        self.ledger.record(task, Cost(category="router_llm", provider=provider.config.model),
                                           entry_id=reservation + ":unknown")
                    self.ledger.release(reservation, billing_complete=billed or not submitted)
        return Route(decision="DEFER", reason="skill_needs_clarification", model_calls=calls)

    @staticmethod
    def _contract(manifest: Manifest, intent: Intent) -> bool:
        return not validate_operation_inputs(manifest.id, intent.inputs) and (
            intent.output_schema is None
            or output_satisfies(manifest.output_schema, intent.output_schema) == "yes"
        )

    def _hybrid(self, intent: Intent) -> Route | None:
        # Eligibility precedes ranking. Never derive search terms from schema syntax.
        docs = []
        incompatible = False
        for row in self.registry.store.rows("""
                SELECT t.manifest FROM tools t JOIN active a ON a.id=t.id AND a.version=t.version
                WHERE t.reviewed=1 AND t.state IN ('temporary','persistent')"""):
            manifest = Manifest.model_validate_json(row["manifest"])
            if not self.registry.compatible(manifest, intent.inputs, intent.side_effect):
                continue
            if not self._contract(manifest, intent):
                incompatible = True
                continue
            docs.append(
                RetrievalDoc(
                    manifest.id,
                    manifest.version,
                    aliases=manifest.aliases,
                    description=manifest.description,
                    operations=manifest.tags,
                    triggers=("CSV 转 JSON", "CSV 转成 JSON")
                    if manifest.id == "native.csv"
                    else (),
                )
            )
        ranked = HybridRetriever(docs).rank(intent.summary)
        if not ranked:
            if incompatible and not docs:
                return Route(decision="DIRECT", reason="incompatible contract")
            return None
        choice = select_candidate(ranked)
        return Route(decision=choice.decision, selected=choice.selected, reason=choice.reason)

    def _local(self, intent: Intent, route: Route) -> Route:
        self.registry.store.emit(
            "route_decided",
            self.registry.clock(),
            task=intent.root_task_id,
            **route.model_dump(),
            retrieved=[route.selected] if route.selected else [],
        )
        return route

    def route(self, intent: Intent) -> Route:
        features = analyze_prompt_intent(intent.summary)
        if features.negated or (features.conceptual and not intent.tool_id):
            return self._local(intent, Route(decision="DIRECT", reason="no requested execution"))
        if intent.tool_id:
            try:
                program, row = self.registry.program(intent.tool_id)
            except ATRError as exc:
                if exc.code != "not_found":
                    raise
                return self._local(intent, Route(decision="DIRECT", reason="unknown explicit tool"))
            else:
                compatible = row["state"] in ACTIVE and row["reviewed"] and self.registry.compatible(
                    program.manifest, intent.inputs, intent.side_effect
                ) and self._contract(program.manifest, intent)
                target = {"tool_id": intent.tool_id, "version": program.manifest.version}
                route_request = record(2, "request", {
                    "task_family": "workflow" if program.manifest.kind == "workflow" else "single",
                    "input_contract_ref": f"{intent.tool_id}@{program.manifest.version}/input",
                    "scope_ref": intent.root_task_id, "summary_ref": "route/summary",
                    "requested_tool": target, "compatible_tools": [target] if compatible else [],
                })
                route_result = record(2, "result", {
                    "decision": "use_pinned" if compatible else "direct",
                    "reason": "compatible_explicit_id" if compatible else "contract_mismatch",
                    "selected": target if compatible else None, "visible_candidates": [],
                    "extra_search_calls": 0, "extra_model_calls": 0,
                })
                result = Route(
                    decision="REUSE" if compatible else "DIRECT",
                    selected=intent.tool_id if compatible else None,
                    reason="compatible explicit tool identifier" if compatible
                    else "explicit tool is unavailable or has an incompatible contract",
                )
                self.registry.store.emit(
                    "route_decided", self.registry.clock(), task=intent.root_task_id,
                    **result.model_dump(), retrieved=[], capability_request=route_request,
                    capability_result=route_result,
                )
                return result
        hits = self.registry.search(
            intent.summary,
            inputs=intent.inputs,
            side_effect=intent.side_effect,
            limit=20,
            include_candidates=False,
            intent_search=True,
        )
        matches = []
        for hit in hits:
            if validate_operation_inputs(hit["id"], intent.inputs):
                continue
            if intent.output_schema is not None:
                program, _ = self.registry.program(hit["id"], hit["version"])
                if not self._contract(program.manifest, intent):
                    continue
            matches.append(hit)
            if len(matches) == 3:
                break
        if not matches and re.search(r"[\u3400-\u9fff]", intent.summary):
            fallback = self._hybrid(intent)
            if fallback:
                return self._local(intent, fallback)
        if hits and not matches:
            return self._local(intent, Route(decision="DIRECT", reason="incompatible contract"))
        exact = [m for m in matches if m["exact"]]
        if exact:
            result = Route(decision="REUSE", selected=exact[0]["id"], reason="compatible exact match")
        elif len(matches) == 1:
            result = Route(decision="REUSE", selected=matches[0]["id"], reason="compatible local retrieval")
        elif intent.simple_command:
            result = Route(decision="DIRECT", reason="existing command; no routing model needed")
        elif intent.explicit_tool_creation and not matches:
            result = Route(decision="CREATE", reason="explicit creation after deduplication")
        elif intent.independent_program and not matches:
            result = Route(decision="EXECUTE_AND_OBSERVE", reason="new independent execution unit")
        elif self.model is None:
            result = Route(decision="DEFER", reason="ambiguity requires main agent")
        else:
            # Only a constrained decision enum is accepted; no returned commands are executed.
            reservation = None
            billed = recorded = called = False
            try:
                if self.ledger:
                    reservation = self.ledger.reserve(intent.root_task_id, self.model.max_cost_usd)
                called = True
                decision, cost = self.model.decide(intent.summary[:1024], matches[:3])
                if self.ledger:
                    self.ledger.record(intent.root_task_id, cost,
                                       entry_id=reservation + ":0" if reservation else None)
                    recorded = True
                    billed = cost.currency == "USD" and cost.amount is not None and not cost.estimated
                    if cost.currency != "USD":
                        raise ATRError("billing_currency", "budgeted routing must report USD")
                    if cost.amount is not None and cost.amount > self.model.max_cost_usd:
                        raise ATRError("adapter_budget", "routing exceeded its declared maximum charge")
                choice = {"decision": decision} if isinstance(decision, str) else decision
                result = Route.model_validate({**choice, "reason": "one bounded model decision", "model_calls": 1})
                if (result.decision == "REUSE" and result.selected not in {m["id"] for m in matches}) or (
                        result.decision == "CREATE" and matches):
                    result = Route(decision="DEFER", reason="model cannot invent a reusable target",
                                   model_calls=1)
                self.registry.store.emit("router_usage", self.registry.clock(),
                                         task=intent.root_task_id, cost=cost.model_dump())
            except Exception:
                result = Route(decision="DEFER", reason="routing model failed or returned invalid enum",
                               model_calls=int(called))
            finally:
                if reservation and self.ledger:
                    if called and not recorded:
                        self.ledger.record(intent.root_task_id, Cost(category="router_llm"),
                                           entry_id=reservation + ":unknown")
                    self.ledger.release(reservation, billing_complete=billed)
        self.registry.store.emit("route_decided", self.registry.clock(), task=intent.root_task_id,
                                 **result.model_dump(), retrieved=[m["id"] for m in matches])
        return result
