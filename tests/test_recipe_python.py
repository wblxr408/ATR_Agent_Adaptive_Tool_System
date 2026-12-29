"""Observable source-to-source migrations on programs absent during synthesis."""

import json

import pytest

from atr import recipe_python as py

BEFORE = b"import legacy as ll\nll.send('secret', timeout=11)\n"
AFTER = b"import modern as ll\nll.post('secret', deadline=11)\n"


def test_transfer_preserves_unrelated_bytes_and_never_runs_source() -> None:
    program = py.learn(BEFORE, AFTER, level=1)
    assert program and py.validate(program)
    assert "secret" not in json.dumps(program)
    source = (
        "import legacy as api\r\n"
        "raise RuntimeError('source must never run')\r\n"
        "def notify(url, timeout):\r\n"
        "    # api.send(timeout=2)\r\n"
        "    message = '中文 api.send()'\r\n"
        "    return message, api.send(\r\n"
        "        url, timeout = timeout,\r\n"
        "    )\r\n"
    ).encode()
    expected = (
        "import modern as api\r\n"
        "raise RuntimeError('source must never run')\r\n"
        "def notify(url, timeout):\r\n"
        "    # api.send(timeout=2)\r\n"
        "    message = '中文 api.send()'\r\n"
        "    return message, api.post(\r\n"
        "        url, deadline = timeout,\r\n"
        "    )\r\n"
    ).encode()
    assert py.apply(json.loads(json.dumps(program)), source) == expected
    assert py.verify(program, source, expected)
    assert py.apply(program, expected) is None
    for invalid in (
        source,
        expected.replace(b"deadline =", b"wrong ="),
        expected.replace(b"# api.send", b"# api.post"),
        expected.replace(b"url,", b"'override',"),
        expected + b"print(1)\n",
    ):
        assert not py.verify(program, source, invalid)


@pytest.mark.parametrize(
    "other",
    [
        b"def fun(legacy): return legacy.send(x, timeout=v)",
        b"legacy = object()",
        b"modern = 1",
        b"from lib import *",
        b"setattr(legacy, 'send', f)",
        b"saved = legacy.send",
        b"legacy.send(x, **args)",
        b"legacy.send(x, timeout=v, deadline=t)",
        b"legacy.unsupported(x)",
        b"bad source code",
    ],
)
def test_reject_unsafe_migration_even_when_one_call_is_clear(other: bytes) -> None:
    program = py.learn(BEFORE, AFTER)
    assert program
    source = b"import legacy\nlegacy.send(x, timeout=t)\n" + other + b"\n"
    assert py.apply(program, source) is None


def test_reject_unrelated_demonstration_edits_and_injected_program() -> None:
    assert py.learn(BEFORE, AFTER.replace(b"secret", b"other")) is None
    assert py.learn(BEFORE, AFTER + b"run()\n") is None
    assert py.learn(BEFORE, BEFORE) is None
    program = py.learn(BEFORE, AFTER)
    assert program
    for field in ("__import__", "post(); run(", "enter\nmalicious()", "return"):
        invalid = json.loads(json.dumps(program).replace("post", field.replace("\n", "\\n")))
        assert not py.validate(invalid)
        assert py.apply(invalid, BEFORE) is None
        assert not py.verify(invalid, BEFORE, AFTER)


def test_source_import_modes_converge_to_one_rule() -> None:
    demo = b"from legacy import send\nsend(url, timeout=x)\n"
    reference = b"from modern import post\npost(url, deadline=x)\n"
    direct = py.learn(BEFORE, AFTER, level=1)
    assert direct
    assert not py.apply(direct, demo)
    assert not py.learn(demo, reference, level=1)
    program = py.learn(demo, reference, level=2)
    assert program and py.family(program) == py.family(direct)
    assert program == py.learn(BEFORE, AFTER, level=2)
    assert py.apply(program, BEFORE) == AFTER
    aliased = b"from legacy import (send as s,)\nvalue=s(url, timeout=y)\n"
    expected = b"from modern import (post as s,)\nvalue=s(url, deadline=y)\n"
    assert py.apply(program, aliased) == expected
    assert py.verify(program, aliased, expected)
    assert py.apply(program, demo + b"post = f\n") is None
    assert py.apply(program, aliased + b"def f(s): return s(url)\n") is None


def test_from_import_migration_rejects_partial_or_unknown_bindings() -> None:
    program = py.learn(BEFORE, AFTER, level=2)
    assert program
    for source in (
        b"from legacy import send, unrelated\nsend(url, timeout=t)",
        b"from legacy import send\nif flag:\n    from stub import send\nsend(url, timeout=x)",
        b"from legacy import send\nsend(x, timeout=t)\nsaved = send",
        b"from .legacy import send\nsend(x, timeout=t)",
        b"from legacy import send\nother.send(x, timeout=t)",
    ):
        assert py.apply(program, source) is None


def test_real_dotted_module_move_and_same_module_keyword_migration() -> None:
    a = b"from urllib.parse import quote\nquote(path)\n"
    b = b"from urllib.parse import quote_plus\nquote_plus(path)\n"
    p = py.learn(a, b, level=2)
    assert p
    source = b"import urllib.parse as u\nprint(u.quote(q), u.unquote(v))\n"
    assert (
        py.apply(p, source) == b"import urllib.parse as u\nprint(u.quote_plus(q), u.unquote(v))\n"
    )
    p = py.learn(b"import x\nx.f(limit=t)\n", b"import x\nx.f(maximum=t)\n", level=2)
    assert p
    assert py.apply(p, b"from x import f\nf(limit=2)\n") == b"from x import f\nf(maximum=2)\n"


def test_composed_rules_work_with_unseen_subsets_and_nested_calls() -> None:
    before = BEFORE + b"ll.open(path, mode=m)\n"
    after = AFTER + b"ll.start(path, flags=m)\n"
    assert py.learn(before, after, level=2) is None
    p = py.learn(before, after)
    assert p and py.family(p) == "legacy:open,send"
    source = b"from legacy import send, open as op\nsend(op(file, mode=t), timeout=x)\n"
    expected = b"from modern import post, start as op\npost(op(file, flags=t), deadline=x)\n"
    assert py.apply(p, source) == expected
    assert py.verify(p, source, expected)
    part = b"import legacy\nlegacy.open(file, mode=m)\n"
    assert py.apply(p, part) == b"import modern\nmodern.start(file, flags=m)\n"
    assert py.apply(p, BEFORE) == AFTER
    assert py.apply(p, source + b"send(url, **other)\n") is None
    assert py.learn(BEFORE * 2, AFTER + AFTER.replace(b"post", b"request")) is None


def test_never_generate_a_chain_or_trust_a_hidden_indirect_caller() -> None:
    x = b"import old\nold.a()\nold.b()\n"
    y = b"import old\nold.b()\nold.c()\n"
    assert py.learn(x, y) is None
    program = py.learn(BEFORE, AFTER)
    assert program
    for extra in [
        b"globals()['ll'].send('x')",
        b"eval('ll.send(url)')",
        b"if ready:\n    import legacy as fallback",
        b"extra = locals()",
        b"def alternate(ll): pass",
        b"for ll in items: pass",
        b"match value:\n    case {'tag': ll}: pass",
        b"from legacy import send as other\nfrom alternate import send as other",
    ]:
        assert py.apply(program, BEFORE + extra + b"\n") is None


def test_invalid_programs_inputs_and_inconsistent_examples_are_rejected() -> None:
    p = py.learn(BEFORE, AFTER)
    assert p
    for invalid in [
        {},
        {**p, "level": True},
        {**p, "v": 2},
        {**p, "module": "a..b"},
        {**p, "rules": [["a", "b", [["x", "y"], ["y", "z"]]]]},
        {**p, "target": "new #"},
        {**p, "rules": [["a", "b", [["x", "y"], ["x", "z"]]]]},
        {**p, "rules": p["rules"] * 9},
        {**p, "rules": [None]},
        {**p, "other": "bogus"},
    ]:
        assert not py.validate(invalid)
        assert not py.apply(invalid, BEFORE)
    for source in [b"", b"\xff", b"\x00", b"#" * 524_288 + BEFORE, b"# coding: latin1\n" + BEFORE]:
        assert py.apply(p, source) is None
        assert not py.verify(p, source, AFTER)
    assert not py.learn(BEFORE + b"ll.send(x, timeout=t)\n", AFTER + b"ll.post(x, maximum=t)\n")


def test_same_spelling_other_module_and_aliases_are_independent() -> None:
    p = py.learn(BEFORE, AFTER)
    assert p
    unrelated = (
        b"import other\nfrom other import send as s\nother.send(t, timeout=1)\ns(t, timeout=2)\n"
    )
    assert py.apply(p, BEFORE + unrelated) == AFTER + unrelated
    repeated = b"import legacy as a, legacy as b\na.send(b.send(x, timeout=v), timeout=y)\n"
    assert (
        py.apply(p, repeated)
        == b"import modern as a, modern as b\na.post(b.post(x, deadline=v), deadline=y)\n"
    )
    assert not py.apply(p, BEFORE + b"from other import send as ll\n")
    assert not py.apply(p, BEFORE + b"import other as ll\n")
    assert not py.apply(p, BEFORE + b"ll.send(x, **opts)\n")
    assert not py.apply(p, BEFORE + b"getattr(ll, 'send')(x)\n")


def test_preexisting_builtin_before_import_is_not_a_migration_target() -> None:
    before = b"from legacy import open\nopen(path)\n"
    after = b"from modern import start\nstart(path)\n"
    p = py.learn(before, after)
    assert p
    assert py.apply(p, b"handle = open('file.txt')\n" + before) is None
    assert py.apply(p, b"def pre(): return open(path)\npre()\n" + before) is None
    moving = py.learn(after, before)
    assert moving
    assert not py.apply(moving, after + b"open('file.txt')\n")


@pytest.mark.parametrize(
    "suffix",
    [
        b"send(*args)",
        b"vars()['send'](x)",
        b"__all__ = ['send']",
        b"def f(x: 'send.Request'): return x",
        b"import importlib as i\ni.import_module('legacy').send(x)",
        b"from importlib import import_module as dynamic\ndynamic('legacy').send(x)",
        b"import sys\nsys.modules['legacy'].send(x)",
        b"from legacy.child import Client",
        b"import legacy.child as helpers",
    ],
)
def test_indirect_or_dynamic_uses_do_not_allow_a_partial_rewrite(suffix: bytes) -> None:
    p = py.learn(BEFORE, AFTER)
    assert p
    source = b"from legacy import send\nsend(x, timeout=t)\n" + suffix + b"\n"
    assert py.apply(p, source) is None


def test_dropped_parameter_edit_cannot_be_certified_by_the_same_planner(monkeypatch):
    from atr import recipe_python as module

    before = b"import oldlib as lib\nlib.send(x, timeout=delay)\n"
    after = b"import modern as lib\nlib.post(x, deadline=delay)\n"
    program = module.learn(before, after)
    assert program
    original = module._plan

    def omit_keyword(tree, program):
        return [e for e in original(tree, program) if e.field != "arg"]

    monkeypatch.setattr(module, "_plan", omit_keyword)
    assert not module.verify(program, before, after.replace(b"deadline=", b"timeout="))
    assert module.apply(program, before) is None
