"""Synthetic-scenario tests targeting individual rules from ASSIGNMENT.md that
the four provided fixture cases don't isolate cleanly: token-pay exhaustion,
tier floors independent of segments, the max_segments cap with spare budget,
the worked front-loading example (same-day credit-before-debit ordering and a
balance that hits exactly $0), the horizon limit, and both Part-2 guardrails.
"""

from __future__ import annotations

from datetime import date

from feasibility.engine import build_payments, evaluate_offer, partition_positions, position_floor
from feasibility.models import Client, CreditorRules, LedgerEntry, Offer, offer_total_cents, round_half_up


def make_client(draft_amount, first, last, ledger=None, current_balance=0, as_of=None):
    as_of = as_of or date(first.year, first.month, first.day)
    return Client(
        draft_amount_cents=draft_amount,
        draft_day=first.day,
        first_draft_date=first,
        last_draft_date=last,
        as_of_date=as_of,
        current_balance_cents=current_balance,
        ledger=ledger if ledger is not None else [],
    )


def make_rules(**kw):
    defaults = dict(
        max_terms=12,
        max_payments=12,
        min_payment_cents=2500,
        max_token_pays=12,
        min_payment_tiers=[],
        even_pays=False,
        is_ballooning_allowed=False,
        max_segments=4,
        bank_fee_cents=0,
        program_fee_pct=0.0,
    )
    defaults.update(kw)
    return CreditorRules(**defaults)


# ---------------------------------------------------------------------------
# Token-pay exhaustion
# ---------------------------------------------------------------------------

def test_token_pay_floor_bumps_after_limit():
    rules = make_rules(max_token_pays=2, min_payment_cents=2500)
    assert position_floor(1, rules) == 2500
    assert position_floor(2, rules) == 2500
    assert position_floor(3, rules) == 2501  # token pays exhausted, must strictly exceed
    assert position_floor(4, rules) == 2501


def test_tier_dominates_token_pay():
    rules = make_rules(max_token_pays=6, min_payment_tiers=[(3, 5000)])
    assert position_floor(2, rules) == 2500
    assert position_floor(3, rules) == 5000  # tier applies regardless of token budget
    assert position_floor(10, rules) == 5000


def test_multiple_tiers_step_up_in_order():
    # min_payment_tiers is a LIST -- verify more than one step-up is honored,
    # not just the single-tier case the fixtures happen to use.
    rules = make_rules(max_token_pays=3, min_payment_tiers=[(4, 4000), (8, 6000)])
    assert position_floor(3, rules) == 2500
    assert position_floor(4, rules) == 4000
    assert position_floor(7, rules) == 4000
    assert position_floor(8, rules) == 6000
    assert position_floor(20, rules) == 6000


def test_staircase_respects_token_pay_exhaustion():
    # k=4, max_token_pays=2: positions 3-4 must strictly exceed the base min.
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 4, 1)
    ledger = [LedgerEntry(date(2026, m, 1), 100000, "credit") for m in range(1, 5)]
    client = make_client(100000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=10100, original_balance_cents=10100,
        settlement_pct=1.0, first_payment_date=date(2026, 1, 1),
    )
    rules = make_rules(max_payments=4, max_terms=4, max_token_pays=2, max_segments=4)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    payments = [row.creditor_payment_cents for row in r.schedule]
    assert payments[0] == 2500 and payments[1] == 2500
    assert payments[2] > 2500 and payments[3] > 2500
    assert sum(payments) == 10100


# ---------------------------------------------------------------------------
# max_segments cap, with spare budget beyond the natural tier count
# ---------------------------------------------------------------------------

def test_extra_segment_budget_isolates_the_surplus():
    """With more segments available than natural tier groups, the surplus
    above the floors should concentrate on the smallest possible tail (ideally
    a single final payment) rather than spreading across a whole tier group --
    that's strictly more front-loaded."""
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 12, 1)
    ledger = [LedgerEntry(date(2026, m, 1), 100000, "credit") for m in range(1, 13)]
    client = make_client(100000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=60000, original_balance_cents=60000,
        settlement_pct=1.0, first_payment_date=date(2026, 1, 1),
    )
    rules = make_rules(
        max_payments=12, max_terms=12, min_payment_cents=2500, max_token_pays=6,
        min_payment_tiers=[(7, 5000)], max_segments=3,
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    payments = [row.creditor_payment_cents for row in r.schedule]
    assert len(payments) == 12
    assert payments[:6] == [2500] * 6
    # with only 2 natural tier groups but 3 segments available, positions 7-11
    # should sit at the bare tier floor (5000) and all surplus should land on
    # position 12 alone.
    assert payments[6:11] == [5000] * 5
    assert payments[11] > 5000
    assert len(set(payments)) <= rules.max_segments


def test_max_segments_one_forces_fallback_to_a_divisible_k():
    # max_segments=1 means the whole schedule must be ONE constant level, which
    # is only achievable when offer_total is evenly divisible by k. 10001 isn't
    # divisible by 2, 3, or 4, so the search must fall all the way back to k=1
    # (any total is trivially "divisible" by itself).
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 4, 1)
    ledger = [LedgerEntry(date(2026, m, 1), 100000, "credit") for m in range(1, 5)]
    client = make_client(100000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=10001, original_balance_cents=10001,
        settlement_pct=1.0, first_payment_date=date(2026, 1, 1),
    )
    rules = make_rules(max_payments=4, max_terms=4, min_payment_cents=2500, max_segments=1)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    payments = [row.creditor_payment_cents for row in r.schedule]
    assert len(payments) == 1
    assert payments == [10001]


def test_partition_positions_uses_the_full_segment_budget():
    # Two natural floor groups, (1,3) and (4,8), with 4 segments available --
    # spare budget of 2 beyond the 2 natural groups. The tail should keep
    # getting split (not just once) until either the budget or the group runs
    # out: [(1,3), (4,6), (7,7), (8,8)], not [(1,3), (4,7), (8,8)].
    floors = [2500, 2500, 2500, 3000, 3000, 3000, 3000, 3000]
    assert partition_positions(floors, 4) == [(1, 3), (4, 6), (7, 7), (8, 8)]
    # spare budget exhausted mid-region: only 1 extra split happens
    assert partition_positions(floors, 3) == [(1, 3), (4, 7), (8, 8)]
    # no spare budget: exactly the natural groups
    assert partition_positions(floors, 2) == [(1, 3), (4, 8)]
    # more budget than positions: splits every position into its own group
    assert partition_positions(floors, 10) == [(i, i) for i in range(1, 9)]


# ---------------------------------------------------------------------------
# Balloon: token-pay exhaustion and tier floors apply to it too (no carve-out
# for the final balloon payment) -- case3_balloon has neither tiers nor a
# tight token-pay budget, so these paths are otherwise untested.
# ---------------------------------------------------------------------------

def test_balloon_respects_token_pay_exhaustion():
    rules = make_rules(is_ballooning_allowed=True, min_payment_cents=2500, max_token_pays=2)
    payments = build_payments(5, 100000, rules, "balloon")
    assert payments[:2] == [2500, 2500]
    assert payments[2] == 2501 and payments[3] == 2501  # token pays exhausted
    assert payments[4] == 100000 - (2500 + 2500 + 2501 + 2501)


def test_balloon_rejects_final_payment_below_tier_floor():
    rules = make_rules(is_ballooning_allowed=True, min_payment_cents=2500, min_payment_tiers=[(3, 50000)])
    # k=3: floors=[2500,2500,50000]; remainder of 35000 falls short of the
    # position-3 tier floor -- must be rejected, not silently allowed.
    assert build_payments(3, 40000, rules, "balloon") is None
    assert build_payments(3, 60000, rules, "balloon") == [2500, 2500, 55000]


def test_balloon_falls_back_to_smaller_k_when_tier_floor_blocks_it():
    # End-to-end: k=5 would need its balloon (position 5) to clear a 50000
    # tier floor but can't, so the search must fall back to k=4, where the
    # tier (active only from position 5 onward) doesn't apply at all.
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 5, 1)
    ledger = [LedgerEntry(date(2026, m, 1), 100000, "credit") for m in range(1, 6)]
    client = make_client(100000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=20000, original_balance_cents=20000,
        settlement_pct=1.0, first_payment_date=date(2026, 1, 1),
    )
    rules = make_rules(
        max_payments=5, max_terms=5, min_payment_cents=2500, max_token_pays=5,
        min_payment_tiers=[(5, 50000)], is_ballooning_allowed=True,
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.pay_shape_used == "balloon"
    payments = [row.creditor_payment_cents for row in r.schedule]
    assert len(payments) == 4  # k=5 rejected, fell back to k=4
    assert payments == [2500, 2500, 2500, 12500]


# ---------------------------------------------------------------------------
# max_terms vs max_payments: the fixtures never set these to different
# values, so min(max_payments, max_terms) is never actually exercised as a
# genuine minimum.
# ---------------------------------------------------------------------------

def test_k_capped_by_the_tighter_of_max_terms_and_max_payments():
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 12, 1)
    ledger = [LedgerEntry(date(2026, m, 1), 100000, "credit") for m in range(1, 13)]
    client = make_client(100000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=9000, original_balance_cents=9000,
        settlement_pct=1.0, first_payment_date=date(2026, 1, 1),
    )
    # max_payments=8 would allow up to 8 payments; max_terms=3 must be the
    # binding cap (k <= min(8, 3) == 3).
    rules = make_rules(max_payments=8, max_terms=3, min_payment_cents=2500, max_token_pays=8)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert len(r.schedule) <= 3


# ---------------------------------------------------------------------------
# A genuine fee-only cadence date: the k creditor payments end well before
# the horizon, and the cushion within those k dates alone isn't enough to
# collect the full fee, so the greedy has to extend onto a cadence date that
# carries no creditor payment at all. None of the four fixtures happen to
# need this (their horizons don't leave room for a cadence date past the
# last creditor payment), so it was previously untested end-to-end.
# ---------------------------------------------------------------------------

def test_fee_only_cadence_date_beyond_last_creditor_payment():
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 6, 1)
    ledger = [LedgerEntry(date(2026, m, 1), 10000, "credit") for m in range(1, 7)]
    client = make_client(10000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=10000, original_balance_cents=40000,
        settlement_pct=0.5, first_payment_date=date(2026, 1, 31),
    )
    rules = make_rules(max_payments=2, max_terms=2, min_payment_cents=2500, max_token_pays=2, program_fee_pct=0.5)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    fee_only_rows = [row for row in r.schedule if row.creditor_payment_cents == 0]
    assert len(fee_only_rows) >= 1
    row = fee_only_rows[0]
    assert row.program_fee_cents > 0
    assert row.bank_fee_cents == 0  # constraint 5/6: fee-only dates never carry a bank fee
    assert row.date > date(2026, 2, 28)  # strictly after the 2 creditor-payment dates
    assert row.date <= client.last_draft_date


# ---------------------------------------------------------------------------
# Rounding: round_half_up must break ties away from zero, not to even
# (Python's builtin round() default). None of the fixture percentages happen
# to land on an exact half-cent, so this was previously untested.
# ---------------------------------------------------------------------------

def test_round_half_up_breaks_ties_away_from_zero():
    assert round(2.5) == 2 and round(4.5) == 4  # Python's banker's rounding, for contrast
    assert round_half_up(2.5) == 3
    assert round_half_up(4.5) == 5


def test_offer_total_rounds_a_true_half_cent_up():
    # 0.5 * 12345 = 6172.5 exactly -- Python's round() would give 6172.
    offer = Offer(creditor="X", creditor_balance_cents=12345, original_balance_cents=12345, settlement_pct=0.5)
    assert offer_total_cents(offer) == 6173


# ---------------------------------------------------------------------------
# No structurally valid k at all: offer_total is smaller than the floor even
# at k=1, so no non-decreasing sequence can ever sum to it, for any shape.
# Additional funds can't fix this since it isn't a cash-flow problem.
# ---------------------------------------------------------------------------

def test_ledger_entries_on_or_before_as_of_date_are_ignored():
    # ASSIGNMENT.md 3: entries dated on or before as_of_date are already baked
    # into current_balance_cents and must not be re-applied. None of the
    # other tests' ledgers contain an entry that old, so this was untested.
    from feasibility.engine import simulate_baseline

    rules = make_rules(max_payments=1, max_terms=1, min_payment_cents=1000, max_token_pays=1)
    ledger = [
        LedgerEntry(date(2025, 12, 31), 5000, "credit"),  # on as_of_date -- must be ignored
        LedgerEntry(date(2026, 1, 1), 10000, "credit"),
    ]
    client = make_client(10000, date(2026, 1, 1), date(2026, 1, 1), ledger=ledger, current_balance=5000, as_of=date(2025, 12, 31))
    balance_after = simulate_baseline(client, rules, [date(2026, 1, 1)], [1000], [date(2026, 1, 1)])
    assert balance_after[date(2026, 1, 1)] == 5000 + 10000 - 1000  # not 5000 + 5000 + 10000 - 1000


def test_no_structural_schedule_reports_a_clear_reason():
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 1, 1)
    ledger = [LedgerEntry(date(2026, 1, 1), 1000, "credit")]
    client = make_client(1000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=50, original_balance_cents=50,
        settlement_pct=1.0, first_payment_date=date(2026, 1, 1),
    )
    rules = make_rules(max_payments=3, max_terms=3, min_payment_cents=2500, max_token_pays=3)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is False
    af = r.additional_funds
    assert af.lump_sum.within_guardrail is False
    assert "no valid payment structure" in af.lump_sum.reason
    assert af.monthly_increment.within_guardrail is False


# ---------------------------------------------------------------------------
# Worked micro-example from ASSIGNMENT.md 6: front-loading, same-day
# credit-before-debit ordering, and a balance that hits exactly $0.
# ---------------------------------------------------------------------------

def test_worked_example_front_loads_fee_and_hits_zero():
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 3, 1)
    ledger = [LedgerEntry(date(2026, m, 1), 10000, "credit") for m in range(1, 4)]
    client = make_client(10000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=25000, original_balance_cents=25000,
        settlement_pct=1.0, first_payment_date=date(2026, 1, 1),
    )
    rules = make_rules(max_payments=3, max_terms=3, min_payment_cents=2500, program_fee_pct=0.2)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert sum(row.creditor_payment_cents for row in r.schedule) == 25000
    # the full $50 program fee is collected on the very first creditor-payment date
    first_row = r.schedule[0]
    assert first_row.date == date(2026, 1, 1)
    assert first_row.program_fee_cents == 5000
    assert sum(row.program_fee_cents for row in r.schedule) == 5000
    # the account is drawn down to exactly $0 by the final (horizon) date
    assert r.schedule[-1].balance_cents == 0
    assert all(row.balance_cents >= 0 for row in r.schedule)


def test_same_day_credit_before_debit():
    # A committed debit lands the same day as a draft credit and as the sole
    # creditor payment. The day's NET (credit - debit - payment) is exactly
    # zero, so this is only feasible if the draft credit is recognized before
    # the debits post that day, per ASSIGNMENT.md 3 ("apply all credits
    # before all debits"). A naive implementation that processed the fixed
    # debit before the draft credit landed would see a transient negative
    # balance and could wrongly report this as infeasible.
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 2, 1)
    ledger = [
        LedgerEntry(date(2026, 1, 1), 10000, "credit"),
        LedgerEntry(date(2026, 1, 1), 8500, "debit"),
        LedgerEntry(date(2026, 2, 1), 10000, "credit"),
    ]
    client = make_client(10000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=1500, original_balance_cents=1500,
        settlement_pct=1.0, first_payment_date=date(2026, 1, 1),
    )
    rules = make_rules(max_payments=1, max_terms=1, min_payment_cents=1000, max_token_pays=1)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.schedule[0].balance_cents == 10000 - 8500 - 1500 == 0
    assert all(row.balance_cents >= 0 for row in r.schedule)


# ---------------------------------------------------------------------------
# Horizon limit: a k that would fit max_payments may not fit the horizon.
# ---------------------------------------------------------------------------

def test_horizon_caps_k_below_max_payments():
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 2, 1)  # only two draft dates -> second cadence date (Feb 28) exceeds horizon
    ledger = [
        LedgerEntry(date(2026, 1, 1), 5000, "credit"),
        LedgerEntry(date(2026, 2, 1), 5000, "credit"),
    ]
    client = make_client(5000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=10000, original_balance_cents=10000,
        settlement_pct=0.3, first_payment_date=date(2026, 1, 31),
    )
    rules = make_rules(max_payments=5, max_terms=5, min_payment_cents=2500, max_token_pays=5)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert len(r.schedule) == 1  # only Jan 31 fits; Feb 28 would exceed the Feb 1 horizon
    assert r.schedule[0].date == date(2026, 1, 31)
    assert all(row.date <= client.last_draft_date for row in r.schedule)


# ---------------------------------------------------------------------------
# Part 2: both guardrails can independently fail.
# ---------------------------------------------------------------------------

def test_part2_guardrails_can_fail():
    as_of = date(2025, 12, 31)
    first = date(2026, 1, 1)
    last = date(2026, 1, 1)
    ledger = [LedgerEntry(date(2026, 1, 1), 1000, "credit")]
    client = make_client(1000, first, last, ledger=ledger, as_of=as_of)
    offer = Offer(
        creditor="X", creditor_balance_cents=100000, original_balance_cents=100000,
        settlement_pct=1.0, first_payment_date=date(2026, 1, 1),
    )
    rules = make_rules(max_payments=1, max_terms=1, min_payment_cents=2500, max_token_pays=1)
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is False
    af = r.additional_funds
    assert af.lump_sum.within_guardrail is False
    assert af.lump_sum.reason != ""
    assert af.monthly_increment.within_guardrail is False
    assert af.monthly_increment.reason != ""
