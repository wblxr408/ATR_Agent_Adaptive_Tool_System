"""Exercise local retrieval and withdrawal across real SQLite connections."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from atr import adaptive
from atr.formula_store import (
    candidates,
    library,
    lookup,
    record,
    rejected,
    retract_vote,
    snapshot,
    summary,
)

P = adaptive.key("project")
C = adaptive.key("role binding")
A = ["sub", ["col", 0], ["col", 1]]
B = ["max", A, ["const", 0]]
T = 12345678.0


def teach(db, program, *seeds, at=T, ok=True):
    for seed in seeds:
        record(db, P, C, adaptive.key(seed), program, at, passed=ok)


def test_retract_one_positive_and_other_threads_keep_their_votes(tmp_path):
    first, second, turn = map(adaptive.key, ("a", "b", "same"))
    with adaptive.connect(tmp_path) as db:
        for thread in first, second:
            record(db, P, C, thread, A, T, passed=True, owner=(thread, turn))
        assert lookup(db, P, C, T) == A
    with adaptive.connect(tmp_path) as db:
        db.execute("BEGIN IMMEDIATE")
        assert not retract_vote(db, first, first, T + 1)
        assert retract_vote(db, first, turn, T + 1)
        assert not retract_vote(db, first, turn, T + 2)
        assert snapshot(db, P, C, T + 2) == (None, [], [A])
        assert summary(db, P, T + 2)["samples"] == 1
        assert retract_vote(db, second, turn, T + 2)
        assert summary(db, P, T + 2)["samples"] == 0


def test_vote_cannot_be_stolen_by_repeating_same_sample_at_same_time(tmp_path):
    thread, turn, other = map(adaptive.key, ("session", "turn", "other"))
    with adaptive.connect(tmp_path) as db:
        record(db, P, C, thread, A, T, passed=True)
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        record(db, P, C, thread, A, T, passed=True, owner=(other, turn))
        record(db, P, C, other, A, T, passed=True, owner=(thread, turn))
        record(db, P, C, other, A, T, passed=True, owner=(other, turn))
        with pytest.raises(ValueError):
            record(db, P, C, turn, A, T, passed=True, owner=(thread, turn))
        assert not retract_vote(db, other, turn, T + 1)
        assert lookup(db, P, C, T + 1) == A


def test_retraction_does_not_resurrect_a_veto_or_delete_a_replacement(tmp_path):
    thread, turn = map(adaptive.key, ("a", "b"))
    with adaptive.connect(tmp_path) as db:
        record(db, P, C, thread, A, T, passed=True, owner=(thread, turn))
        record(db, P, C, thread, A, T + 1, passed=False)
        teach(db, B, "a", "b", at=T + 2)
        assert not retract_vote(db, thread, turn, T + 2)
        assert snapshot(db, P, C, T + 2) == (B, [A], [B])


def test_corrupt_owner_binding_cannot_delete_another_tasks_vote(tmp_path):
    first, second, turn = map(adaptive.key, ("a", "b", "same"))
    with adaptive.connect(tmp_path) as db:
        for thread in first, second:
            record(db, P, C, thread, A, T, passed=True, owner=(thread, turn))
        db.execute(
            "UPDATE formula_evidence SET seal=(SELECT seal FROM formula_evidence WHERE sample=?) "
            "WHERE sample=?",
            (first, second),
        )
        assert not retract_vote(db, second, turn, T + 1)
        assert retract_vote(db, first, turn, T + 1)
        assert summary(db, P, T + 2)["samples"] == 1


def test_invalid_owner_cannot_add_a_vote_or_remove_a_success(tmp_path):
    thread, turn = map(adaptive.key, ("a", "b"))
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "first")
        for owner in (("raw", turn), (thread,), (thread, "raw")):
            with pytest.raises(ValueError):
                record(db, P, C, turn, A, T, passed=True, owner=owner)
        with pytest.raises(ValueError):
            record(db, P, C, turn, A, T, passed=False, owner=(thread, turn))
        assert snapshot(db, P, C, T) == (None, [], [A])


def test_concurrent_retraction_has_exactly_one_effect(tmp_path):
    thread, turn = map(adaptive.key, ("a", "b"))
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "first")
        record(db, P, C, turn, A, T, passed=True, owner=(thread, turn))

    def withdraw(_):
        with adaptive.connect(tmp_path) as db:
            return retract_vote(db, thread, turn, T + 1)

    with ThreadPoolExecutor(max_workers=3) as ex:
        assert sum(ex.map(withdraw, range(3))) == 1
    with adaptive.connect(tmp_path) as db:
        assert summary(db, P, T + 2)["samples"] == 1


def test_retraction_obeys_host_rollback_and_expiry(tmp_path):
    thread, turn = map(adaptive.key, ("a", "b"))
    with adaptive.connect(tmp_path) as db:
        assert not retract_vote(db, thread, turn, T)
        record(db, P, C, thread, A, T, passed=True, owner=(thread, turn))
    with adaptive.connect(tmp_path) as db:
        db.execute("BEGIN IMMEDIATE")
        assert not retract_vote(db, thread, turn, T - 1)
        assert retract_vote(db, thread, turn, T + 3)
        db.rollback()
        assert candidates(db, P, C, T + 4) == [A]
        db.execute("BEGIN IMMEDIATE")
        assert not retract_vote(db, thread, turn, T + adaptive.WINDOW + 1)


def test_only_independent_publications_reach_another_task(tmp_path):
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "first", "first")
        assert lookup(db, P, C, T) is None
        teach(db, A, "second")
    with adaptive.connect(tmp_path, create=False) as db:
        assert lookup(db, P, C, T) == A
        assert lookup(db, adaptive.key("other"), C, T) is None
        assert lookup(db, P, adaptive.key("other"), T) is None
        assert summary(db, P, T)["samples"] == 2
        assert summary(db, adaptive.key("other"), T)["contracts"] == 0
        assert lookup(db, P, C, T - 1) is None
        assert lookup(db, P, C, T + adaptive.WINDOW + 1) is None


def test_conflict_counterexample_replacement_and_bad_version_retry(tmp_path):
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "one", "two")
        teach(db, B, "three")
        assert lookup(db, P, C, T) is None
        assert summary(db, P, T)["conflicts"] == 1
        teach(db, A, "one", ok=False)
        assert rejected(db, P, C, T) == [A]
        assert lookup(db, P, C, T) is None
        teach(db, B, "four")
        teach(db, A, "stale", "stale2", at=T + 1)
        assert lookup(db, P, C, T + 1) == B
        assert summary(db, P, T + 1)["eligible"] == 1
        assert summary(db, P, T + 1)["rejected"] == 1
        assert rejected(db, P, C, T + adaptive.WINDOW + 1) == []


def test_snapshot_exposes_pending_alternatives_without_approving_conflict(tmp_path):
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "one", "two")
        assert snapshot(db, P, C, T) == (A, [], [A])
        teach(db, B, "three")
        chosen, bad, pending = snapshot(db, P, C, T)
        assert chosen is None and bad == []
        assert A in pending and B in pending
        teach(db, A, "three", ok=False)
        assert candidates(db, P, C, T) == [B]
        assert snapshot(db, P, C, T) == (None, [A], [B])
        teach(db, B, "four")
        assert snapshot(db, P, C, T) == (B, [A], [B])


def test_library_cross_role_binding_expiry_conflict_and_veto(tmp_path):
    family = adaptive.key("same model and width")
    with adaptive.connect(tmp_path) as db:
        teach(db, B, "old1", "old2")
        assert library(db, P, family, T) == []
        c = adaptive.key("other roles")
        record(db, P, c, adaptive.key(0), A, T, passed=True, family=family)
        assert library(db, P, family, T) == []
        record(db, P, c, adaptive.key(1), A, T, passed=True, family=family)
        assert library(db, P, family, T) == [A]
        assert library(db, P, adaptive.key("other model"), T) == []
        assert library(db, adaptive.key("other project"), family, T) == []
        assert library(db, P, family, T + adaptive.WINDOW + 1) == []
        record(db, P, c, adaptive.key(2), B, T, passed=True, family=family)
        assert library(db, P, family, T) == []
        record(db, P, c, adaptive.key(3), B, T, passed=False, family=family)
        assert library(db, P, family, T) == [A]
        record(db, P, c, adaptive.key(4), A, T, passed=False, family=family)
        assert library(db, P, family, T) == []


def test_current_snapshot_with_only_scoped_read_permission(tmp_path):
    family = adaptive.key("metrics")
    with adaptive.connect(tmp_path) as db:
        for i in (1, 2):
            record(db, P, C, adaptive.key(i), A, T, passed=True, family=family)
    with adaptive.connect(tmp_path, create=False) as db:

        def restricted(action, first, *_):
            if action == sqlite3.SQLITE_PRAGMA or (
                action == sqlite3.SQLITE_READ and first != "formula_evidence"
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(restricted)
        assert snapshot(db, P, C, T) == (A, [], [A])
        assert library(db, P, family, T) == [A]


def test_prior_scope_revoked_on_next_read_across_live_connections(tmp_path):
    family = adaptive.key("time")
    with adaptive.connect(tmp_path) as db:
        for i in (1, 2):
            record(db, P, C, adaptive.key(i), A, T, passed=True, family=family)
    with adaptive.connect(tmp_path) as reader:
        assert snapshot(reader, P, C, T) == (A, [], [A])
        assert library(reader, P, family, T) == [A]
        with adaptive.connect(tmp_path) as writer:
            record(writer, P, C, adaptive.key(3), A, T, passed=False, family=family)
        assert snapshot(reader, P, C, T) == (None, [A], [])
        assert library(reader, P, family, T) == []


def test_stale_proof_and_amended_member_record_quarantine_a_whole_contract(tmp_path):
    family = adaptive.key("time")
    with adaptive.connect(tmp_path) as db:
        for i in (1, 2, 3):
            record(db, P, C, adaptive.key(i), A, T, passed=True, family=family)
        assert library(db, P, family, T) == [A]
        db.execute(
            "UPDATE formula_evidence SET proof=? WHERE sample=?",
            (adaptive.key("old schema"), adaptive.key(2)),
        )
        assert snapshot(db, P, C, T) == (None, [], [])
        assert library(db, P, family, T) == []


def test_legacy_effective_but_cannot_claim_an_unobserved_family(tmp_path):
    family = adaptive.key("same model")
    with adaptive.connect(tmp_path) as db:
        db.execute("""CREATE TABLE formula_evidence(
            project TEXT,contract TEXT,body TEXT,sample TEXT,passed INTEGER,at REAL,
            proof TEXT,members TEXT,PRIMARY KEY(project,contract,body,sample))""")
        body = '["sub",["col",0],["col",1]]'
        for sample in (adaptive.key(0), adaptive.key(1)):
            proof = adaptive.key("formula-1", P, C, body, sample, 1, T, "")
            db.execute(
                "INSERT INTO formula_evidence VALUES (?,?,?,?,?,?,?,?)",
                (P, C, body, sample, 1, T, proof, ""),
            )
        assert lookup(db, P, C, T) == A
        assert library(db, P, family, T) == []
        record(db, P, C, adaptive.key(2), A, T, passed=True, family=family)
        assert library(db, P, family, T) == []
        record(db, P, C, adaptive.key(3), A, T, passed=True, family=family)
        assert library(db, P, family, T) == [A]
        other = adaptive.key("other")
        db.execute("UPDATE formula_evidence SET family=?", (other,))
        assert library(db, P, other, T) == []
        assert lookup(db, P, C, T) is None


def test_library_deduplicates_versions_and_declines_excess_candidates(tmp_path):
    family = adaptive.key("family")
    with adaptive.connect(tmp_path) as db:
        for i in range(18):
            k = max(0, i - 1)
            prog = ["add", ["col", k % 4], ["const", (0, 1, 2, 10, 100)[k // 4]]]
            for x in (0, 1):
                record(db, P, adaptive.key(i), adaptive.key(x), prog, T, passed=True, family=family)
            assert len(library(db, P, family, T)) == (k + 1 if k < 16 else 0)


def test_duplicate_reports_do_not_renew_old_success(tmp_path):
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "one")
        teach(db, A, "one", "two", at=T + 10)
        assert lookup(db, P, C, T + 10) == A
        assert lookup(db, P, C, T + adaptive.WINDOW + 1) is None
        teach(db, A, "next", at=T + adaptive.WINDOW + 2)
        assert lookup(db, P, C, T + adaptive.WINDOW + 2) == A


def test_withdrawal_and_replacement_rollback_together(tmp_path):
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "one", "two")
    with pytest.raises(RuntimeError), adaptive.connect(tmp_path) as db:
        db.execute("BEGIN IMMEDIATE")
        teach(db, A, "three", ok=False)
        teach(db, B, "three", "four")
        assert lookup(db, P, C, T) == B
        raise RuntimeError("simulated lost host lease")
    with adaptive.connect(tmp_path) as db:
        assert lookup(db, P, C, T) == A
        assert rejected(db, P, C, T) == []


def test_concurrent_reports_do_not_outvote_a_counterexample(tmp_path):
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "one", "two")

    def update(ok):
        with adaptive.connect(tmp_path) as db:
            teach(db, A, "one", ok=ok)

    with ThreadPoolExecutor(max_workers=3) as ex:
        list(ex.map(update, [True, False, True]))
    with adaptive.connect(tmp_path) as db:
        assert lookup(db, P, C, T) is None
        assert rejected(db, P, C, T) == [A]


@pytest.mark.parametrize(
    "invalid", [["col", 5], ["const", 987654], ["call", "secret"], ["col", True]]
)
def test_data_only_programs_and_redacted_keys(tmp_path, invalid):
    with adaptive.connect(tmp_path) as db:
        with pytest.raises(ValueError):
            teach(db, invalid, "s")
        with pytest.raises(ValueError):
            record(db, P, C, "secret", A, T, passed=True)
        assert lookup(db, P, C, T) is None


def test_modified_binding_cannot_earn_credit(tmp_path):
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "one", "two")
        assert lookup(db, P, C, T) == A
        db.execute("UPDATE formula_evidence SET body=?", ('["col",1]',))
        assert lookup(db, P, C, T) is None
        assert summary(db, P, T)["eligible"] == 0


def test_overlapping_training_sets_cannot_gain_votes_after_member_list_damage(tmp_path):
    with adaptive.connect(tmp_path) as db:
        record(db, P, C, adaptive.key(0), A, T, passed=True, members=(adaptive.key("common"),))
        db.execute("UPDATE formula_evidence SET members=?", (adaptive.key("unrelated"),))
        record(db, P, C, adaptive.key(1), A, T, passed=True, members=(adaptive.key("common"),))
        assert lookup(db, P, C, T) is None


def test_damaged_local_experience_store_keeps_status_and_reuse_available(tmp_path):
    with adaptive.connect(tmp_path) as db:
        db.execute("CREATE TABLE formula_evidence(id TEXT)")
        assert lookup(db, P, C, T) is None
        assert rejected(db, P, C, T) == []
        assert summary(db, P, T)["contracts"] == 0


def test_bounded_experience_does_not_evict_a_counterexample(tmp_path):
    with adaptive.connect(tmp_path) as db:
        teach(db, A, "one", ok=False)
        for n in range(512):
            record(db, P, adaptive.key(n), adaptive.key("sample"), B, T, passed=True)
        assert summary(db, P, T)["contracts"] <= 128
        assert rejected(db, P, C, T) == [A]
        teach(db, B, "x", "y")
        assert lookup(db, P, C, T) == B
        assert lookup(db, P, adaptive.key(511), T) is None


def test_overlapping_features_or_resampled_subset_never_buy_a_second_vote(tmp_path):
    with adaptive.connect(tmp_path) as db:
        for n, keys in enumerate([range(6), range(1, 6), range(5, 11)]):
            record(
                db, P, C, adaptive.key(n), A, T, passed=True, members=tuple(map(adaptive.key, keys))
            )
        assert summary(db, P, T)["samples"] == 1
        assert lookup(db, P, C, T) is None
        record(
            db,
            P,
            C,
            adaptive.key(4),
            A,
            T,
            passed=True,
            members=tuple(map(adaptive.key, range(11, 15))),
        )
        assert lookup(db, P, C, T) == A
        record(
            db,
            P,
            C,
            adaptive.key(4),
            A,
            T,
            passed=False,
            members=tuple(map(adaptive.key, range(11, 15))),
        )
        assert rejected(db, P, C, T) == [A]
