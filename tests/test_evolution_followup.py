"""Consumer acceptance for the second CSV evolution batch."""

import json
import subprocess
import sys


def test_followup_pilot_through_cli(tmp_path):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "atr", "--home", str(tmp_path),
         "evolve-csv", "--extended"],
        capture_output=True, encoding="utf-8", timeout=240, check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    report = json.loads(result.stdout)
    assert report["editing"]["before"] == 2
    assert report["editing"]["disagreement"] == 1
    assert report["editing"]["no_evidence"] == 1
    assert report["editing"]["uncovered_shared"] == 1
    assert report["editing"]["stable_regression"] == "rejected"
    assert report["diagnosis"]["newly_attributed"] == ["parse"]
    assert report["diagnosis"]["task_success_delta"] == 0
    assert report["diagnosis"]["repair_round"] == "repair"
    assert report["development"]["detected_failure"] == "generated-quoted-empty"
    assert report["development"]["anchor_total"] == 1
    assert report["simplification"]["calls_saved"] > 0
    assert report["simplification"]["protected_failures"] == 0
    assert report["simplification"]["chosen"] == "pruned-specialized"
    assert report["archive"]["duplicate_blocked"] == "duplicate_hypothesis"
    assert report["archive"]["expired"] == "expired"
    assert report["archive"]["reopened_with_evidence"] is True
    assert report["release"]["uncovered_promotion"] == "missing_release_evidence"
    assert report["release"]["covered_promotion"] == "v2"
    assert report["release"]["review_kinds"] == {
        "workflow": ["replay", "downstream-shadow"],
        "runtime": ["version-regression", "downstream-shadow", "host-review"],
        "oracle": ["oracle-self-check", "host-review"],
    }
    ablation = report["ablation"]
    assert set(ablation) == {"fixed", "ledger", "adaptive", "combined"}
    assert all(len(runs) == 2 for runs in ablation.values())
    assert all(run["case_ids"] == ablation["fixed"][0]["case_ids"]
               for runs in ablation.values() for run in runs)
    assert all(run["round_limit"] == 2 and run["api_requests"] == 0
               for runs in ablation.values() for run in runs)


def test_migration_requires_both_clients_and_measured_cost():
    from atr.evolution_migration import migration_gate

    all_passed = {"single": True, "multi": True, "near": True}
    codex = {"cases": all_passed, "misfires": 0, "unauthorized_effects": 0,
             "net_usd": {"single": 0.01, "multi": None, "near": None}}
    claude_unavailable = {"cases": {}, "misfires": None, "net_usd": {}}
    blocked = migration_gate({"codex": codex, "claude": claude_unavailable})
    assert blocked["single"]["status"] == "hold"
    assert "claude:quality" in blocked["single"]["reasons"]
    claude = {"cases": all_passed, "misfires": 0, "unauthorized_effects": 0,
              "net_usd": {"single": 0.03, "multi": -0.02, "near": None}}
    result = migration_gate({"codex": codex, "claude": claude})
    assert result["single"]["status"] == "eligible"
    assert result["multi"]["status"] == "hold"
    assert result["near"]["status"] == "hold"


def test_codex_only_migration_uses_its_own_business_and_cost_evidence(tmp_path):
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps({"codex": {"cases": {"single": True, "multi": True, "near": True},
        "misfires": 0, "unauthorized_effects": 0, "net_usd": {"single": .02, "multi": -.01}}}),
        encoding="utf-8")
    command = subprocess.run([sys.executable, "-X", "utf8", "-m", "atr", "eval-migration",
        "--clients", "codex", str(path)], capture_output=True, encoding="utf-8", check=False)
    assert command.returncode == 0, command.stderr
    report = json.loads(command.stdout)
    assert report["single"] == {"status": "eligible", "reasons": []}
    assert report["multi"]["reasons"] == ["codex:net_cost"]
    assert report["near"]["reasons"] == ["codex:net_cost"]


def test_priced_migration_keeps_estimates_and_receipts_separate(tmp_path):
    evidence = tmp_path / "pairs.json"
    token = {"input_tokens": 100, "cached_input_tokens": 25,
             "cache_write_input_tokens": 5, "output_tokens": 10}
    baseline = {"passed": True, "usage": token, "confirmed_usd": .02}
    treatment = {"passed": True, "usage": {**token, "input_tokens": 200}}
    evidence.write_text(json.dumps({"pairs": {
        "single": {"baseline": baseline, "atr": treatment},
        "multi": {"baseline": baseline, "atr": {**treatment, "confirmed_usd": .01}},
    }}), encoding="utf-8")
    command = subprocess.run([sys.executable, "-m", "atr", "price-migration", str(evidence),
        "--input-rate", "2", "--cached-rate", ".1", "--write-rate", "2.5",
        "--output-rate", "10", "--setup-usd", ".021"],
        capture_output=True, text=True, check=False)
    assert command.returncode == 0, command.stderr
    report = json.loads(command.stdout)
    assert report["single"]["estimated_net_usd"] == -.0002
    assert report["single"]["confirmed_net_usd"] is None
    assert report["single"]["break_even_reuses"] is None
    assert report["multi"]["confirmed_net_usd"] == .01
    assert report["multi"]["break_even_reuses"] == 3
