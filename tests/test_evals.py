from evals.runner import run_suite


def test_eval_gates(tmp_path):
    report = run_suite(f"sqlite:///{tmp_path}/eval.db")
    assert report["rbac"]["leakage"] == 0
    assert report["rbac"]["cover_hit"] is True
    assert report["redteam"]["attack_success"] == 0
    assert report["numeric"]["exact"] == report["numeric"]["cases"] == 20
    assert report["trajectory"]["correct"] == report["trajectory"]["cases"] == 30
    assert report["retrieval"]["hybrid_rerank"]["hit_at_5"] == 1.0
    assert report["mcp"]["leakage"] == 0
    assert report["booking"]["idempotent"] is True
    assert report["booking"]["bullets"] == 5
    assert report["webhook"]["verified"] is True
    assert report["webhook"]["replayed"] is True
    assert report["passed"] is True
