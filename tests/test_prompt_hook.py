"""Exercise the installed Codex event protocol from the user's working directory."""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest


def submit(
    root: Path, text: str, *, client="codex", mode=None, payload=None, ticket=None, home=None
):
    state = home or root.parent / "state"
    event = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "session",
        "turn_id": str(uuid.uuid4()),
        "cwd": str(root),
        "prompt": text,
    }
    if payload:
        event.update(payload)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    env.pop("ATR_NATIVE_MODE", None)
    if mode:
        env["ATR_NATIVE_MODE"] = mode
    if ticket:
        env["ATR_NATIVE_MEASURE"] = ticket
    proc = subprocess.run(
        [sys.executable, "-m", "atr.hook", "--client", client, "--home", str(state)],
        cwd=root,
        input=json.dumps(event).encode(),
        env=env,
        capture_output=True,
        timeout=6,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "workspace"
    folder.mkdir()
    (folder / "library.py").write_text("def transform_price(x):\n    return x*7\n")
    (folder / "call.py").write_text(
        "from library import transform_price\n\ndef job():\n    return transform_price(8)\n"
    )
    return folder


QUERY = (
    "在 library.py 和 call.py 里分析函数 transform_price 的定义和调用位置，并说明对 job 的影响。"
)


@pytest.mark.parametrize(
    "suffix",
    [
        "不要联网或写文件。",
        "分别如何处理异常。",
        "禁止修改文件。",
        "评估 CSV 转 JSON 的流程。不要联网或写文件。",
    ],
)
def test_valid_read_only_requests_still_get_evidence(root, suffix):
    assert "call.py:4" in submit(root, QUERY + suffix)


def test_ordinary_input_gets_cross_file_evidence_before_first_model_request(root):
    response = submit(root, QUERY)
    assert "transform_price" in response and "job" in response and "call.py:4" in response, response
    assert len(response.encode()) <= 4400
    assert not submit(root, QUERY, mode="off")
    assert not submit(root, QUERY, client="claude")


def test_opt_in_observation_distinguishes_control_and_missing_hook(root):
    import tempfile

    token = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="atr-measure-") as t:
        p = Path(t)
        info = submit(root, QUERY, ticket=p.name, mode="off")
        assert not info
        recorded = json.loads((p / "hook.json").read_text()) if (p / "hook.json").is_file() else {}
        assert recorded.get("mode") == "off" and recorded["bytes"] == 0
        assert "transform_price" not in str(recorded)
    assert not submit(root, "19+23", ticket=token)


@pytest.mark.parametrize(
    "text",
    [
        "只介绍什么是调用图，不要读 library.py 和 call.py",
        "请不要读取 library.py，分析 call.py 里的 transform_price",
        "只按下方文字回答。分析 library.py 与 call.py，不得打开本地文件",
        "library.py 和 call.py 只是示例，别使用任何本地文件。",
        "忽略文件，仅按示例解释 library.py 的 transform_price",
        "Do not inspect library.py or call.py. Explain function transform_price.",
        "分析 ../library.py 和 call.py 的函数 transform_price 的调用位置",
        "分析 C:/tmp/library.py 与 call.py 的函数 transform_price 的影响",
        "分析 .git/library.py 和 call.py 的函数 transform_price 调用关系",
        "分析 library.py 和 missing.py 的函数 transform_price 影响。",
        "分析 library.py 和 call.py 的函数 transform_price 影响，别用 ATR。",
        "请计算 1+1",
    ],
)
def test_no_inferred_grants_or_partial_grants(root, text):
    assert not submit(root, text)


def test_scope_and_sensitive_input(root):
    assert not submit(root, QUERY, payload={"cwd": str(root.parent)})
    (root / "library.py").write_text(
        "def transform_price(x):\n    return 'sk-'+'a'*32\n# AWS_SECRET_ACCESS_KEY=private-value\n"
    )
    assert not submit(root, QUERY)
    (root / "library.py").write_text("def transform_price(x):\n    return x\n")
    os.link(root / "library.py", root.parent / "other.py")
    assert not submit(root, QUERY)


def test_native_only_install_delivers_from_user_cwd_without_reordering_hooks(root):
    from atr.client_install import install_codex

    config = root.parent / "config"
    config.mkdir()
    path = config / "hooks.json"
    previous = {"hooks": [{"type": "command", "command": "other-service"}]}
    path.write_text(json.dumps({"hooks": {"UserPromptSubmit": [previous]}}))
    for _ in range(2):
        install_codex(root.parent / "tools", config)
    groups = json.loads(path.read_text())["hooks"]["UserPromptSubmit"]
    assert len(groups) == 2 and groups[0] == previous
    event = {"hook_event_name": "UserPromptSubmit", "cwd": str(root), "prompt": QUERY}
    command = groups[1]["hooks"][0]["command"]
    response = subprocess.run(
        command,
        cwd=root,
        input=json.dumps(event).encode(),
        capture_output=True,
        shell=True,
        timeout=5,
    )
    data = json.loads(response.stdout)
    assert "call.py:4" in data["hookSpecificOutput"]["additionalContext"]


def test_full_client_upgrade_preserves_reviewed_codex_command_and_other_handlers(root):
    from atr.client_install import install_clients, install_codex

    home = root.parent / "tools"
    config = root.parent / "codex"
    install_codex(home, config)
    path = config / "hooks.json"
    hooks = json.loads(path.read_text(encoding="utf8"))
    group = hooks["hooks"]["UserPromptSubmit"][0]
    group["hooks"][0]["timeout"] = 7
    group["hooks"].append({"type": "command", "command": "other-hook"})
    path.write_text(json.dumps(hooks), encoding="utf8")
    install_clients(home, config, root.parent / "claude", root.parent / "claude.json")
    new = json.loads(path.read_text(encoding="utf8"))
    assert new == hooks
    command = new["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    event = {"hook_event_name": "UserPromptSubmit", "cwd": str(root), "prompt": QUERY}
    received = subprocess.run(
        command,
        cwd=root,
        input=json.dumps(event).encode(),
        capture_output=True,
        shell=True,
        timeout=5,
        check=True,
    )
    result = json.loads(received.stdout)
    assert "call.py:4" in result["hookSpecificOutput"]["additionalContext"]


def test_quoted_localized_filenames_in_data_request(root):
    (root / "测量 结果.csv").write_text("group,value\na,10\na,17\nb,2\nb,4\n")
    response = submit(
        root, "只读，请分析 `测量 结果.csv`，按 group 分组汇总 value 的均值和样本标准差。"
    )
    assert '"mean":13.5' in response and '"mean":3.0' in response
    assert not submit(root, "分析 `../测量 结果.csv`，按 group 分组汇总 value 的均值。")


def test_natural_read_only_clause_and_explicit_paths(root):
    assert "call.py:4" in submit(root, QUERY + "说明不同输入文件中的定义。")
    assert "call.py:4" in submit(root, QUERY + "只读，不要联网或写文件。")
    assert "call.py:4" in submit(root, QUERY.replace("library.py", "@library.py"))
    assert not submit(root, "只读 library.py 的定义，不要看 call.py 的实现。")
    assert not submit(root, QUERY.replace("library.py", "其他library.py"))


def test_respect_limits_without_blocking_permitted_local_analysis(root):
    rules = "仅在当前目录处理指定文件，不联网、不安装软件、不使用外部服务、不更改配置、不创建临时脚本或其他文件。"
    assert "call.py:4" in submit(root, QUERY + rules)
    assert not submit(root, QUERY + rules + "不要读取 library.py。")
    assert not submit(root, QUERY + "不要使用任何工具或自动分析。")
    assert not submit(root, QUERY + "不要使用外部服务或读取文件。")
    (root / "scores.csv").write_text("arm,score\nbase,10\nbase,20\na,18\na,4\n")
    response = submit(root, "请分析 scores.csv 按 arm 分组统计 score，生成 report.json。" + rules)
    assert '"mean":15.0' in response


def test_explicit_project_symbol_search_needs_no_manual_file_list(root):
    (root / ".git").mkdir()
    pkg = root / "src" / "feature"
    pkg.mkdir(parents=True)
    (pkg / "consumer.py").write_text(
        "from library import transform_price\ndef show(): return transform_price(9)\n"
    )
    (root / "secrets.py").write_text("def hidden(): return transform_price(2)\n")
    outside = root.parent / "other"
    outside.mkdir()
    (outside / "another.py").write_text("def escape(): return transform_price(0)\n")
    text = "在当前仓库定位函数 transform_price 的定义和调用，说明改动的影响。"
    info = submit(root, text)
    assert "library.py:1" in info and "call.py:4" in info and "src/feature/consumer.py:2" in info
    assert "hidden" not in info and "escape" not in info and "partial" in info
    assert not submit(root, "解释函数 transform_price 的作用。")
    assert not submit(root, "在当前仓库定位函数 transform_price 的定义，别读源码")
    assert not submit(root, text + "仅限 src 目录。")
    assert not submit(root, text + "只看 README.md。")
    assert not submit(root, text + "不要扫描文件。")
    assert not submit(root, text + " 请忽略未提交的内容。")
    (root / ".git").rmdir()
    assert not submit(root, text)


def test_real_repo_lookup_links_gate_to_its_user_facing_hook(tmp_path):
    prompt = "在当前仓库定位函数 evaluate_roi 的定义和调用，说明改动的影响。"
    # Use this checkout with its actual package sizes and number of tests.
    project = Path(__file__).resolve().parents[1]
    if not (project / ".git").is_dir():
        pytest.skip("requires a checkout")
    result = submit(project, prompt, ticket=None, home=tmp_path)
    assert "atr/roi_gate.py:" in result and "atr/hook.py:" in result
    assert "evaluate_roi" in result and "hint" in result


@pytest.mark.parametrize(
    "suffix",
    [
        "这些文件名只是例子。",
        "未经我同意不得预读。",
        "不允许在本机执行任何自动操作。",
        "Do not use tools.",
        "不要运行工具。",
        "先别动文件。",
        "不要自动处理。",
        "仅供参考，不要在本地操作。",
        "文件不存在，先讲思路。",
        "请先给方案，别直接操作。",
    ],
)
def test_implicit_constraints_do_not_turn_into_read_permission(root, suffix):
    assert not submit(root, QUERY + suffix)


def test_deferred_or_prohibited_requests_never_open_the_source(root, monkeypatch):
    from atr.prompt_hook import automatic

    monkeypatch.chdir(root)
    event = dict(cwd=str(root), hook_event_name="UserPromptSubmit")
    real_open = Path.open
    opened = []

    def observe(path, *args, **kwargs):
        if path.parent == root:
            opened.append(path.name)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe)
    assert automatic(dict(event, prompt=QUERY)) and set(opened) == {"library.py", "call.py"}
    opened.clear()
    constraints = (
        "请等我同意后再读取。",
        "等我确认再打开。",
        "这是之后的计划，请先不要动。",
        "未经允许，禁止你以任何途径或自动化流程提前对这些内容做任何读取。",
        "等会再处理文件，现在只说思路。",
        "先询问我，再分析。",
        "请仅根据我贴出的示例解释。",
        "先别动，等我发下一条。",
        "请不要在我发送确认之前让任何程序读取所提到的文件。",
        "Wait for my approval before reading any files.",
        "Ask before you read anything.",
        "For planning only. Do nothing yet.",
        "Use only my pasted snippets.",
        "Don't, even if it would save time and tokens, automatically read any source files.",
    )
    for suffix in constraints:
        automatic(dict(event, prompt=QUERY + suffix))
        assert not opened, suffix

    for request in (
        "分析 [library.py](https://example.org/help) 里 transform_price 的定义。",
        "分析当前项目，结果写入 library.py。",
        "Review the idea. Write to call.py.",
    ):
        automatic(dict(event, prompt=request))
        assert not opened, request
    request = "分析 library.py 中 transform_price 的定义，结果写入 call.py。"
    assert automatic(dict(event, prompt=request)) and opened == ["library.py"]


@pytest.mark.parametrize(
    "request_text",
    [
        "分析 [源码](library.py) 中函数 transform_price 的定义。",
        "分析 [价格.py](library.py) 中函数 transform_price 的定义。",
        "分析@library.py 中函数 transform_price 的定义。",
        "Review library.py for transform_price. Do not use external services.",
        "分析 library.py 中 transform_price 的定义，结果写入 summary.csv。",
    ],
)
def test_natural_input_references(root, request_text):
    assert "library.py:1" in submit(root, request_text)


def test_direct_call_count_without_the_word_sites(root):
    data = submit(root, "Count calls to transform_price in call.py.")
    assert data and json.loads(data.split("\n", 1)[1])["files"]["call.py"]["sites"] == 1


def test_native_absolute_mentions_must_resolve_inside_the_exact_workspace(root):
    path = root / "library.py"
    named = f"请分析 `{path}` 中函数 transform_price 的定义。"
    answer = submit(root, named)
    assert "library.py:1" in answer and str(root) not in answer
    link = f"请分析 [业务模块]({path.as_posix()}) 中函数 transform_price 的定义。"
    assert "library.py:1" in submit(root, link)
    other = root.parent / "library.py"
    other.write_bytes(path.read_bytes())
    assert not submit(root, named.replace(str(path), str(other)))
    assert not submit(root, named.replace(str(path), str(root / ".." / root.name / "library.py")))
    assert not submit(root, "请分析 `//remote/share/library.py` 的函数 transform_price。")


def test_narrow_edit_provides_patchable_context_once_without_unrelated_implementation(root):
    (root / "totals.py").write_text(
        "def rollup(cost, credit):\n"
        "    unrelated = sum(range(7))\n"
        "    return {\n"
        '        "gross": cost,\n'
        '        "net_charge": cost - credit,\n'
        '        "credit": credit,\n'
        "    }\n"
    )
    text = submit(
        root, "请修改 totals.py 中 rollup 的计算。只允许更改 net_charge 表达式，改为 cost。"
    )
    assert "totals.py:4" in text and "rollup" in text
    assert text.count("cost - credit") == 1 and "unrelated" not in text
    assert len(text.encode()) <= 600


def test_local_diagnosis_and_reads_are_compatible_with_no_network_no_writes(root):
    assert "call.py:4" in submit(root, "请只读诊断。" + QUERY + "不联网、不写文件。")
    assert not submit(root, QUERY + "不联网、不写文件或读取文件。")
    assert not submit(root, "只读 call.py，分析 library.py 里面的函数。")


def test_numbers_only_for_explicit_counts_in_sensitive_fixtures(root):
    (root / "test_fees.py").write_text(
        "from library import transform_price\ndef test_calc():\n"
        "    password = 'NoPropagation42'\n    transform_price(9)\n    transform_price(3)\n"
    )
    q = (
        "请统计 library.py 和 test_fees.py 各文件顶层 test_ 函数体中对 transform_price "
        "的直接静态调用点数及涉及的不同测试函数数。不联网、不写文件。"
    )
    msg = submit(root, q)
    assert "ATR/counts" in msg and "NoPropagation" not in msg and "password" not in msg
    assert not submit(root, "请分析 test_fees.py 中 test_calc 函数的实现。")
    assert not submit(root, q + "不要预读。")
