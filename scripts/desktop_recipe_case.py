"""Two-turn mixed-domain fixture for the paired desktop acceptance runner."""

from pathlib import Path
from typing import Any

from scripts.recipe_benchmark import _extended, cases


def task() -> dict[str, Any]:
    suite = {case.name: case for case in (*cases(), *_extended())}
    inputs: dict[str, bytes] = {}
    outputs = {}
    sources = []
    for name, stem, ext in (
        ("paired_report", "report", "py"),
        ("repeat_pairs", "repeat", "py"),
        ("change_spread", "measure", "csv"),
    ):
        case = suite[name]
        group = [f"{stem}_{role}.{ext}" for role in ("before", "accepted", "target")]
        inputs.update(zip(group, (case.demo, case.label, case.target), strict=True))
        outputs[f"{stem}_result.{ext}"] = case.expected
        sources.append(group)

    def verify(path: Path, turn: int) -> dict[str, bool]:
        from scripts.desktop_dev import _read

        checked = {}
        for name, raw in (inputs | outputs).items():
            try:
                checked[name] = _read(path, name) == raw
            except (OSError, ValueError):
                checked[name] = False
        if turn == 1:
            for future in list(outputs)[1:]:
                checked[future] = not (path / future).exists()
        return checked

    return dict(
        files=inputs,
        outputs=list(outputs),
        sources=sources,
        verify=verify,
        prompts=[
            "统计库的两个调用需要一起升级。参照 report_before.py 和已验收的 report_accepted.py，迁移 report_target.py，交付 report_result.py。改全调用点，保留其他所有字节。不要执行代码、修改输入或生成其他文件。",
            "再参照 repeat_before.py 和已验收的 repeat_accepted.py，迁移 repeat_target.py 到 repeat_result.py，注意导入写法不同，保留其他所有字节。然后参照 measure_before.csv 和已核准的 measure_accepted.csv 汇总 measure_target.csv 到 measure_result.csv。保留分组首次出现顺序及样例字段，有限小数精确，其他按六位小数取最近、正中取偶，去尾零。结果均用 UTF-8 和 LF。保留首轮成果，不改输入，不执行代码，不创建其他文件。",
        ],
    )
