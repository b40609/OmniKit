"""PC-HIST-030：同一 PR 或分支改工作包名稱，仍合計審查輪次。"""
import json
import subprocess
import sys
import tempfile
from argparse import Namespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import dispatch
import homes


def review(work, **extra):
    return {"schema_version": 2, "project": "Example", "task": "verify", "role": "reviewer",
            "work_id": work, "verdict": "pass", **extra}


def test_pr_aliases_and_pending_count_once():
    rows = [review("wp-a", pr=53, branch="fix/x")] * 3 + [review("wp-a-r3fix", pr=53)]
    with pytest.raises(SystemExit, match=r"PR #53.*4 輪"):
        dispatch.enforce_review_circuit_breaker({}, rows, task="verify", project="example",
                                                work_id="another", pr=53, branch="fix/y")
    assert dispatch.count_work_reviews({}, rows, work_id="wp-b", project="example", pr=54, branch="fix/x") == 0
    assert dispatch.count_work_reviews({}, rows, work_id="wp-a", project="example", pr=53, branch="fix/x") == 4
    assert dispatch.count_work_reviews({}, rows, project="other", pr=53) == 0
    pending = review("pr-53-rc", brief_id="b1")
    assert dispatch.count_work_reviews({}, rows, [pending, pending], "pr53-v2", project="Example") == 5
    with pytest.raises(SystemExit, match="防繞過"):
        dispatch.enforce_review_circuit_breaker({}, [review(f"PR #53-{i}") for i in range(3)],
                                                task="verify", project="Example")


def test_branch_before_and_after_opening_pr():
    rows = [review("first", branch="refs/heads/fix/A"), review("second", pr=53, branch="fix/A"),
            review("skip", branch="fix/A", verdict="skipped"), review("eval", branch="fix/A", origin="eval"),
            review("timeout", branch="fix/A", infra_issue="harness_timeout")]
    assert dispatch.count_work_reviews({}, rows, work_id="third", project="example", branch="fix/A", pr=53) == 2
    assert dispatch.count_work_reviews({}, rows, work_id="third", project="example", pr=53) == 2
    assert dispatch.count_work_reviews({}, rows, work_id="third", project="example", branch="fix/B") == 0
    result = dispatch.enforce_review_circuit_breaker(
        {}, rows, [review("new", branch="fix/A")], task="verify", project="Example",
        work_id="third", branch="fix/A", force_reason="fixture")
    assert result["next_round"] == 4 and result["forced_by"] == "fixture"


def test_mixed_scope_cannot_restart_rounds():
    rows = [review("a", branch="fix/x"), review("pr53-b", branch="fix/x"), review("c", pr=53)]
    for scope in ({"pr": 53}, {"branch": "fix/x"}, {"pr": 53, "branch": "fix/x"}):
        with pytest.raises(SystemExit, match="3 輪"):
            dispatch.enforce_review_circuit_breaker({}, rows, task="verify", project="Example",
                                                    work_id="renamed", **scope)
    with pytest.raises(SystemExit, match="防繞過"):
        dispatch.enforce_review_circuit_breaker({}, rows, task="verify", project="Example")


@pytest.mark.parametrize("new_ref", [None, "fix/new"])
def test_work_links_branch_history_to_pr(new_ref):
    rows = [review("a", branch="fix/x"), review("a", pr=53, branch=new_ref),
            review("pr53-r3", pr=53, branch=new_ref)]
    for work, scope in [("pr53-r4", {}), ("renamed", {"branch": "fix/x"}), ("a", {})]:
        assert dispatch.count_work_reviews({}, rows, work_id=work, project="example", **scope) == 3
    with pytest.raises(SystemExit, match="防繞過"):
        dispatch.enforce_review_circuit_breaker({}, rows, task="verify", project="Example")


def test_reused_branch_never_sums_distinct_prs():
    rows = [review("a", branch="fix/x", pr=53)] * 2 + [review("b", branch="fix/x", pr=54)]
    assert dispatch.count_work_reviews({}, rows, work_id="new", project="example", branch="fix/x") < 3
    assert dispatch.count_work_reviews({}, rows, work_id="new", project="example", branch="fix/x", pr=55) == 0


def test_reused_branch_isolates_pre_pr_records_owned_by_other_prs():
    two_prs = [
        review("wp-53", branch="fix/x"), review("wp-53", pr=53, branch="fix/x"),
        review("wp-54", branch="fix/x"), review("wp-54", pr=54, branch="fix/x"),
    ]
    assert dispatch.count_work_reviews({}, two_prs, work_id="wp-53", project="Example", pr=53) == 2
    assert dispatch.count_work_reviews({}, two_prs, work_id="wp-54", project="Example", pr=54) == 2
    assert dispatch.count_work_reviews({}, two_prs, work_id="wp-new", project="Example", branch="fix/x") == 2
    three_prs = two_prs + [review("wp-55", branch="fix/x"), review("wp-55", pr=55, branch="fix/x")]
    assert dispatch.enforce_review_circuit_breaker({}, three_prs, task="verify", project="Example")["rounds_used"] == 0
    finished = [review("wp-53", branch="fix/x")] * 2 + [review("wp-53", pr=53, branch="fix/x")]
    assert dispatch.count_work_reviews({}, finished, work_id="wp-55", project="Example", pr=55, branch="fix/x") == 0
    assert dispatch.count_work_reviews(
        {}, finished + [review("wp-55", pr=55, branch="fix/x")], work_id="wp-55", project="Example", pr=55) == 1


def test_cross_pr_work_id_reuse_cannot_reduce_existing_pr_rounds():
    rows = [review("a", branch="fix/x"), review("b", pr=53, branch="fix/x"), review("c", pr=53, branch="fix/x")]
    other_pend = [review("a", pr=54, branch="fix/y")]
    assert dispatch.count_work_reviews({}, rows, other_pend, work_id="fourth", project="Example", pr=53) == 3
    with pytest.raises(SystemExit, match="防繞過"):
        dispatch.enforce_review_circuit_breaker({}, rows, other_pend, task="verify", project="Example")
    for other_done in (review("a", pr=54, branch="fix/y"), review("a", pr=54, branch="fix/x")):
        assert dispatch.count_work_reviews({}, rows + [other_done], work_id="fourth", project="Example", pr=53) == 3
        with pytest.raises(SystemExit, match="防繞過"):
            dispatch.enforce_review_circuit_breaker({}, rows + [other_done], task="verify", project="Example")
    late_rows = [review("a", pr=53, branch="fix/x")] * 2 + [review("b", branch="fix/x"), review("b", pr=54, branch="fix/y")]
    assert dispatch.count_work_reviews({}, late_rows, work_id="fourth", project="Example", pr=53) == 3


@pytest.mark.parametrize(("key", "value"), [("project", "Other"), ("work", "decoy"),
                                           ("role", "author"), ("origin", "eval")])
def test_review_cannot_be_reclassified_even_without_pr(key, value):
    pending = dict(review("a"), target="review")
    with pytest.raises(SystemExit, match="不可改寫"):
        dispatch.apply_pending(Namespace(**{key: value}), pending)


def test_equivalent_scope_is_accepted():
    pending = dict(review("a"), target="review", pr=53, branch="fix/x")
    args = Namespace(pr="#53", branch="refs/heads/fix/x", project="example")
    dispatch.apply_pending(args, pending)
    assert args.review_scope == {"pr": 53, "branch": "fix/x"}


def test_legacy_pending_allows_filling_work_project_but_locks_scope_and_unscoped():
    legacy = {"task": "code-small", "role": "reviewer"}
    args = Namespace(work="demo-1", project="Demo", role=None, origin="field")
    dispatch.apply_pending(args, legacy)
    assert (args.work, args.project, args.role) == ("demo-1", "Demo", "reviewer")
    for key, value in (("role", "author"), ("origin", "eval"), ("pr", "99"), ("branch", "fix/x")):
        with pytest.raises(SystemExit, match="不可改寫"):
            dispatch.apply_pending(Namespace(**{key: value}), legacy)
    unscoped = {"task": "verify", "role": "reviewer", "project": "Example",
                "work_id": dispatch.UNSCOPED_REVIEW_WORK_ID}
    with pytest.raises(SystemExit, match="不可改寫"):
        dispatch.apply_pending(Namespace(work="decoy"), unscoped)
    with pytest.raises(SystemExit, match="不可改寫"):
        dispatch.apply_pending(Namespace(work="pr999-decoy"), legacy)
    scoped_no_work = {"task": "verify", "role": "reviewer", "project": "Example", "branch": "fix/x"}
    for bad_work in ("demo-1", "pr999-decoy"):
        with pytest.raises(SystemExit, match="不可改寫"):
            dispatch.apply_pending(Namespace(work=bad_work), scoped_no_work)
    pre_upgrade = {"task": "verify", "role": "reviewer", "work_id": "pr114-scope"}
    ok_args = Namespace(pr="114")
    dispatch.apply_pending(ok_args, pre_upgrade)
    assert ok_args.work == "pr114-scope"
    with pytest.raises(SystemExit, match="不可改寫"):
        dispatch.apply_pending(Namespace(pr="999"), pre_upgrade)
    legacy_pr_num = {"task": "verify", "role": "reviewer", "project": "Example", "pr_number": 53, "work_id": "third"}
    ln_args = Namespace(pr="53")
    dispatch.apply_pending(ln_args, legacy_pr_num)
    assert ln_args.review_scope == {"pr": 53}
    legacy_pr_num_no_work = {"task": "verify", "role": "reviewer", "project": "Example", "pr_number": 53}
    with pytest.raises(SystemExit, match="不可改寫"):
        dispatch.apply_pending(Namespace(work="demo-1"), legacy_pr_num_no_work)


def test_auto_branch_and_inflight_scope(tmp_path, monkeypatch):
    with tempfile.TemporaryDirectory(prefix="rs") as short_dir:
        root = Path(short_dir)
        env = homes.isolated_environ(root / "h")
        for key in homes.CONFIG_ENV_VARS:
            monkeypatch.delenv(key, raising=False)
        for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
            monkeypatch.setenv(key, env[key])
        repo = root / "Example"
        repo.mkdir()
        subprocess.run(["git", "-c", "core.longpaths=true", "init", "-q", "--template=", "-b", "main"],
                       cwd=repo, check=True, env=env)
        subprocess.run(["git", "-c", "core.longpaths=true", "config", "core.longpaths", "true"],
                       cwd=repo, check=True, env=env)
        with monkeypatch.context() as mp:
            mp.chdir(repo)
            args = Namespace(work="another", pr=None, branch=None)
            assert dispatch._review_scope(args, "Example") == {}
            subprocess.run(["git", "-c", "core.longpaths=true", "symbolic-ref", "HEAD", "refs/heads/fix/x"],
                           check=True, env=env)
            assert dispatch._review_scope(args, "other") == {}
            scope = dispatch._review_scope(args, "example")
            assert scope == {"branch": "fix/x"}
    monkeypatch.setattr(dispatch, "_INFLIGHT_REVIEWS", {("example", "original", 53, "fix/x"): 1})
    with pytest.raises(SystemExit, match="分支 fix/x"):
        dispatch.enforce_review_circuit_breaker({}, [review("old", branch="fix/x")] * 2,
                                                task="verify", project="Example", work_id="new", **scope)


def test_brief_log_roundtrip_isolated(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    state = home / ".omnikit"
    for key in homes.CONFIG_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    for key, val in homes.isolated_environ(home, base={}).items():
        monkeypatch.setenv(key, val)
    pol = dispatch.policy(ROOT / "data")
    table = dispatch.resolved(pol, dispatch.personal(dispatch.SAMPLE_PROFILE), "claude")
    monkeypatch.setattr(dispatch, "context", lambda *a, **kw: (ROOT / "data", state, "sample", dispatch.SAMPLE_PROFILE))
    monkeypatch.setattr(dispatch, "live_view", lambda *a, **kw: {"table": table, "burn": None})
    monkeypatch.setattr(dispatch, "test_tampering_alert_for", lambda *_: None)
    cmd = ["brief", "--task", "verify", "--author-class", "gemini-carbon", "--project", "Example",
           "--track", "--json", "--pr", "53", "--branch", "refs/heads/fix/x"]
    for name in ("wp-a", "alt", "alt-2"):
        assert dispatch.main([*cmd, "--work", name]) == 0
        brief = json.loads(capsys.readouterr().out)
        assert brief["review_scope"] == {"pr": 53, "branch": "fix/x"}
        if name == "wp-a":
            log = ["log", "--from-brief", brief["brief_id"], "--verdict", "pass", "--subject-pass", "yes"]
            with pytest.raises(SystemExit, match="不可改寫"):
                dispatch.main([*log, "--pr", "54"])
            assert dispatch.main(log) == 0
            capsys.readouterr()
            row = dispatch.read_log(dispatch.log_path(state))[0][0]
            assert (row["pr"], row["branch"], row["work_id"]) == (53, "fix/x", "wp-a")
    with pytest.raises(SystemExit, match=r"PR #53.*3 輪"):
        dispatch.main([*cmd, "--work", "new-name"])
    assert len(dispatch.list_pending(state)) == 2
    with pytest.raises(SystemExit, match="PR 編號一致"):
        dispatch.main([*cmd, "--work", "pr54-next"])
