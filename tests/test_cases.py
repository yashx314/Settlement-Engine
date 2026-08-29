"""Example expectations for the four provided cases.

These assert the verdict, the pay shape, and the Part 2 minima. They do not
pin an exact schedule (several valid schedules may exist) except where the
assignment's own worked constraints make one property unambiguous (exact
sum, non-decreasing, no fee before the first payment, etc.) -- see
tests/test_shapes.py for deeper, synthetic-scenario coverage of the
individual rules (token-pays, tiers, segments cap, horizon limit, same-day
ordering, and guardrail-exceeded Part 2 cases).
"""

from __future__ import annotations

from datetime import date

import pytest

from feasibility.engine import evaluate_offer
from feasibility.models import load_case, offer_total_cents


def _run(case: str):
    client, offer, rules = load_case(f"cases/{case}")
    return evaluate_offer(client, offer, rules)


def _assert_generic_schedule_invariants(client, offer, r):
    """Checks that must hold for ANY feasible schedule, regardless of shape."""
    assert r.schedule
    total = offer_total_cents(offer)
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    # constraint 2: exact sum
    assert sum(payments) == total
    # constraint 3: non-decreasing
    assert payments == sorted(payments)
    # constraint 1: horizon
    assert all(row.date <= client.last_draft_date for row in r.schedule)
    # constraint 5: bank fee only on dates carrying a creditor payment
    for row in r.schedule:
        if row.creditor_payment_cents == 0:
            assert row.bank_fee_cents == 0
    # constraint 10: balance never negative
    assert all(row.balance_cents >= 0 for row in r.schedule)
    # constraint 6(a): no fee before the first creditor-payment date
    first_pay_date = min(row.date for row in r.schedule if row.creditor_payment_cents > 0)
    assert all(row.date >= first_pay_date for row in r.schedule if row.program_fee_cents > 0)


def test_case1_feasible_even():
    client, offer, rules = load_case("cases/case1_feasible_even")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.pay_shape_used == "even"
    _assert_generic_schedule_invariants(client, offer, r)
    payments = [row.creditor_payment_cents for row in r.schedule]
    # "as equal as possible": every payment is one of two adjacent cent values
    assert max(payments) - min(payments) <= 1
    assert all(row.bank_fee_cents == rules.bank_fee_cents for row in r.schedule)


def test_case2_infeasible_minima():
    r = _run("case2_infeasible_minima")
    assert r.feasible is False
    af = r.additional_funds
    assert af is not None
    assert af.lump_sum.amount_cents == 10000
    assert af.lump_sum.within_guardrail is True
    assert af.monthly_increment.amount_cents == 2500
    assert af.monthly_increment.num_drafts == 5
    assert af.monthly_increment.within_guardrail is True


def test_case3_requires_balloon():
    client, offer, rules = load_case("cases/case3_balloon")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    # this creditor allows ballooning; the solver defers payment into a final balloon
    assert r.pay_shape_used == "balloon"
    _assert_generic_schedule_invariants(client, offer, r)
    payments = [row.creditor_payment_cents for row in r.schedule]
    # every payment but the last sits exactly at the base minimum floor
    assert all(p == rules.min_payment_cents for p in payments[:-1])
    assert payments[-1] > rules.min_payment_cents


def test_case4_tiered_minimums():
    client, offer, rules = load_case("cases/case4_tiers")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.pay_shape_used == "staircase"
    _assert_generic_schedule_invariants(client, offer, r)
    # payments 7+ must respect the $50 tier floor
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    assert all(p >= 5000 for p in payments[6:])
    # max_segments == 2: at most 2 distinct payment levels
    assert len(set(payments)) <= rules.max_segments
