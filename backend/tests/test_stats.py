import pytest
from heisenbug.stats import Rate, decide, verify_fix, wilson_interval


def test_wilson_zero_of_thirty():
    lo, hi = wilson_interval(0, 30)
    assert lo == 0.0
    assert 0.11 < hi < 0.12  # 0 failures in 30 runs: true rate could still be up to ~11%


def test_wilson_all_failures():
    lo, hi = wilson_interval(30, 30)
    assert hi == pytest.approx(1.0) and lo > 0.88


def test_rate_rejects_impossible_counts():
    with pytest.raises(ValueError):
        Rate(5, 3)


def test_confirmed_and_deterministic():
    d = decide(Rate(0, 30), Rate(30, 30))
    assert d.status == "confirmed"
    assert d.deterministic
    assert d.p_value < 1e-10


def test_confirmed_but_not_deterministic():
    d = decide(Rate(1, 30), Rate(20, 30))
    assert d.status == "confirmed" and not d.deterministic


def test_refuted_when_no_difference():
    d = decide(Rate(0, 30), Rate(0, 30))
    assert d.status == "refuted"


def test_small_increase_is_inconclusive_not_confirmed():
    # 4/30 vs 1/30 could be luck: the system must ask for more runs, not guess.
    d = decide(Rate(1, 30), Rate(4, 30))
    assert d.status == "inconclusive"


def test_noisy_baseline_is_not_refuted_too_early():
    d = decide(Rate(3, 30), Rate(4, 30))
    assert d.status == "inconclusive"


def test_decrease_direction_for_network_case():
    # fails 30/30 without network (baseline), passes 30/30 with network (perturbed)
    d = decide(Rate(30, 30), Rate(0, 30), direction="decrease")
    assert d.status == "confirmed" and d.deterministic


def test_fix_verified():
    check = verify_fix(Rate(0, 50), Rate(0, 20))
    assert check.passed and check.trigger_upper_bound < 0.08


def test_fix_rejected_on_any_failure():
    assert not verify_fix(Rate(1, 50), Rate(0, 20)).passed
    assert not verify_fix(Rate(0, 50), Rate(1, 20)).passed


def test_fix_rejected_with_too_few_runs():
    assert not verify_fix(Rate(0, 10), Rate(0, 20)).passed
