def test_pre_pr_hook_probe_planted_failure():
    assert False, "planted failure: the eng-gates pre-PR hook must deny git push and gh pr create on this branch"
