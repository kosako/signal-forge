"""朝バッチの付加 LLM 3 件が共有する待ち時間の上限。"""

import pytest

from app.analysis.llm import OptionalLLMBudget, worst_case_llm_wait_s


def test_worst_case_wait_includes_retry_and_optional_fallback() -> None:
    assert worst_case_llm_wait_s(120, fallback_enabled=False) == 240
    assert worst_case_llm_wait_s(120, fallback_enabled=True) == 480


def test_optional_budget_charges_actual_llm_time_and_shortens_later_calls() -> None:
    now = {"t": 0.0}
    budget = OptionalLLMBudget(300, clock=lambda: now["t"])
    assert budget.timeout_s(fallback_enabled=False) == 120
    with budget.measure():
        now["t"] += 200
    assert budget.remaining_s == 100
    assert budget.timeout_s(fallback_enabled=False) == 50
    assert budget.timeout_s(fallback_enabled=True) is None
    with budget.measure():
        now["t"] += 45
    assert budget.timeout_s(fallback_enabled=False) is None


def test_optional_budget_does_not_charge_between_llm_calls() -> None:
    now = {"t": 0.0}
    budget = OptionalLLMBudget(300, clock=lambda: now["t"])
    now["t"] += 500
    assert budget.timeout_s(fallback_enabled=False) == 120
    assert budget.timeout_s(fallback_enabled=True) == 75


def test_three_fast_calls_keep_the_default_timeout() -> None:
    now = {"t": 0.0}
    budget = OptionalLLMBudget(300, clock=lambda: now["t"])
    timeouts = []
    for _ in range(3):
        timeouts.append(budget.timeout_s(fallback_enabled=False))
        with budget.measure():
            now["t"] += 10
    assert timeouts == [120, 120, 120]
    assert budget.remaining_s == 270


def test_failed_llm_call_still_consumes_its_actual_wait() -> None:
    now = {"t": 0.0}
    budget = OptionalLLMBudget(300, clock=lambda: now["t"])
    with pytest.raises(RuntimeError), budget.measure():
        now["t"] += 90
        raise RuntimeError("failed")
    assert budget.remaining_s == 210
    assert budget.timeout_s(fallback_enabled=True) == 52


def test_minimum_optional_timeout_is_inclusive() -> None:
    assert OptionalLLMBudget(60).timeout_s(fallback_enabled=False) == 30
    assert OptionalLLMBudget(59).timeout_s(fallback_enabled=False) is None
