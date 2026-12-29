import base64
from pathlib import Path
from typing import Any

from test_acceptance import runtime, sample
from test_proxies import EvidenceAdapter, research_program

from atr.control.authority import BehaviorRule, ResourceScope, TrustedCase
from atr.models import Check, CreateRequest, ExecuteRequest, Permissions, Program
from atr.policy import Policy
from atr.runtime.sandbox import SandboxOutcome
from atr.service import Runtime


def _review(rt: Runtime, program: Program, case: TrustedCase, scope: ResourceScope) -> str:
    owner = rt.control.issue_task(scope=scope)
    rt.control.approve_program(program, cases=[case])
    tool = rt.tool_create(
        CreateRequest(root_task_id=owner.root_task_id, program=program), context=owner
    )["tool_id"]
    report = rt.tool_review(tool, context=owner)
    assert report.passed, report
    return tool


def test_binary_bundle_reaches_execution_unchanged_and_survives_registration(
    tmp_path: Path,
) -> None:
    payload = b'{"sum":6}'
    program = Program(
        manifest=sample().manifest, binary_files={"payload.bin": base64.b64encode(payload).decode()}
    )

    class FileConsumer:
        def run(self, spec: Any, cancel: Any) -> SandboxOutcome:
            return SandboxOutcome("succeeded", 0, stdout=spec.files["payload.bin"])

    program.manifest.checks = [Check(inputs={"numbers": [1]}, expected={"sum": 6})]
    with runtime(tmp_path) as rt:
        rt.sandbox = FileConsumer()
        rule = BehaviorRule(checks=[Check(expected={"sum": 6})])
        tool = _review(
            rt,
            program,
            TrustedCase(inputs={"numbers": [1]}, rule=rule),
            ResourceScope(tool_actions={"project.sum": ["create", "review"]}),
        )
        consumer = rt.control.issue_task()
        request = rt.control.authorize_operation(
            consumer,
            ExecuteRequest(
                root_task_id=consumer.root_task_id,
                mode="tool",
                tool_id=tool,
                inputs={"numbers": [2]},
            ),
            business_key="read-binary-payload",
            rule=rule,
        )
        result = rt.execute(request, context=consumer)
        assert rt.output(result) == {"sum": 6}


def test_model_secret_capability_cannot_be_omitted(tmp_path: Path) -> None:
    class Credentialed(EvidenceAdapter):
        required_secrets = ["provider-key"]

    adapter = Credentialed()
    with runtime(
        tmp_path,
        policy=Policy(network_capabilities=["research"], secret_capabilities=["provider-key"]),
        adapters={"research": adapter},
    ) as rt:
        task = rt.control.issue_task(scope=ResourceScope(adapters=["research"]))
        program = research_program()
        rule = BehaviorRule(checks=[Check(expected_path="fact_status", expected="unknown")])
        rt.control.approve_program(program, cases=[TrustedCase(rule=rule)])
        request = rt.control.authorize_operation(
            task,
            ExecuteRequest(root_task_id=task.root_task_id, program=program),
            business_key="fetch-evidence",
            rule=rule,
        )
        result = rt.execute(request, context=task)
        assert result.error_code == "permission_denied"
        assert adapter.calls == 0


def test_review_writes_use_disposable_workspace(tmp_path: Path) -> None:
    class Writer:
        def run(self, spec: Any, cancel: Any) -> SandboxOutcome:
            (spec.workspace / "value.txt").write_text("changed")
            return SandboxOutcome("succeeded", 0, b'{"sum":5}')

    program = sample()
    program.manifest.permissions = Permissions(
        file_read=["workspace"], file_write=["workspace", "artifacts"]
    )
    program.manifest.side_effect = "workspace_write"
    with runtime(tmp_path, policy=Policy(allow_workspace_write=True)) as rt:
        (rt.workspace / "value.txt").write_text("original")
        rt.sandbox = Writer()
        _review(
            rt,
            program,
            TrustedCase(
                inputs={"numbers": [2, 3]},
                rule=BehaviorRule(
                    checks=[Check(expected={"sum": 5})], expected_changes={"value.txt": "changed"}
                ),
            ),
            ResourceScope(
                tool_actions={"project.sum": ["create", "review"]},
                read_paths=["value.txt"],
                write_paths={"value.txt": ["update"]},
            ),
        )
        assert (rt.workspace / "value.txt").read_text() == "original"


def test_redaction_holds_when_reading_inside_credential_value(tmp_path: Path) -> None:
    rt = runtime(tmp_path, secrets=["long-sensitive-credential"])
    (rt.workspace / "report.txt").write_text("start long-sensitive-credential end")
    fragment = rt.read("workspace_read", path="report.txt", offset=10, limit=8)
    assert "-sensiti" not in fragment["text"]
    assert fragment["text"] == "ACTED] e"
