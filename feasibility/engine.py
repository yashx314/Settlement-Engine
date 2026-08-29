"""Settlement feasibility & fee-scheduling engine.

See README.md for the design writeup (objective, shape interpretation,
k-selection, and Part-2 algorithm). Summary of the approach:

  * The creditor-payment AMOUNTS (k, and each payment's cents value) are pure
    combinatorics driven by the creditor rules (floors/tiers/token-pays/
    segments/exact-sum) -- they don't depend on the client's cash flow at all.
  * Only the TIMING of program-fee collection depends on cash flow. Given a
    fixed payment schedule, the fee is placed via a greedy "water-filling"
    pass: at each cadence date, take the maximum amount that can't push the
    balance negative at that date or any later date, using the min future
    balance of the fee-less trajectory as the safety ceiling. This is
    provably the most front-loaded placement for a fixed payment schedule.
  * Which k to use is chosen by brute force: build a candidate for every
    valid k (largest first), discard structurally- or cash-flow-infeasible
    ones, and rank the survivors by comparing their cumulative-fee-by-date
    curves (lexicographic max = most front-loaded wins).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from feasibility.models import (
    Client,
    CreditorRules,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
    round_half_up,
)


@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    # lump-sum only:
    date: date | None = None
    # monthly-increment only:
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    # One of "even", "staircase", or "balloon" — the shape your solution produced
    # (driven by the creditor flags). None when infeasible.
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:
            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


# ---------------------------------------------------------------------------
# Floors: base minimum, token-pay rule, and tier step-ups.
#
# In ANY valid non-decreasing schedule, the payments sitting exactly at the
# base minimum must form a PREFIX of the sequence (you can't dip back down to
# the global minimum after rising above it). So "at most max_token_pays may
# equal the base minimum" is equivalent to: position i may sit at the base
# minimum only if i <= max_token_pays (and no tier has kicked in yet); beyond
# that, position i must strictly exceed the base minimum by at least one cent.
# ---------------------------------------------------------------------------

def position_floor(i: int, rules: CreditorRules) -> int:
    tier_floor = rules.min_payment_cents
    for frm, min_cents in rules.min_payment_tiers:
        if i >= frm:
            tier_floor = max(tier_floor, min_cents)
    if tier_floor > rules.min_payment_cents:
        return tier_floor
    return rules.min_payment_cents if i <= rules.max_token_pays else rules.min_payment_cents + 1


def floors_for_k(k: int, rules: CreditorRules) -> list[int]:
    return [position_floor(i, rules) for i in range(1, k + 1)]


# ---------------------------------------------------------------------------
# Segment partitioning for staircases.
#
# A staircase may use at most `max_segments` distinct payment levels. Since
# the sequence must be non-decreasing, the positions sharing one level always
# form a contiguous block. We start from the "natural" tier boundaries (where
# the floor itself steps up), merge from the RIGHT if there are more natural
# groups than segments allow (merging late groups only inflates already-late,
# already-expensive positions), and otherwise spend any spare segment budget
# splitting the tail off into ever-smaller groups -- ideally a single final
# position -- so that whatever surplus above the floors is needed to hit the
# exact offer_total lands on the latest possible payment(s), not spread
# across early ones.
# ---------------------------------------------------------------------------

def partition_positions(floors: list[int], max_segments: int) -> list[tuple[int, int]] | None:
    k = len(floors)
    if max_segments < 1:
        return None
    groups: list[tuple[int, int]] = []
    start = 0
    for i in range(1, k):
        if floors[i] != floors[i - 1]:
            groups.append((start + 1, i))
            start = i
    groups.append((start + 1, k))

    while len(groups) > max_segments:
        if len(groups) < 2:
            return None
        a = groups.pop()
        b = groups.pop()
        groups.append((b[0], a[1]))

    # Spend any spare segment budget continuing to peel singletons off the
    # tail -- not just once, but repeatedly, from whichever is currently the
    # rightmost NON-singleton group (which, after the first peel, is usually
    # the group just before the new singleton, not groups[-1] itself).
    while len(groups) < max_segments:
        idx = len(groups) - 1
        while idx >= 0 and groups[idx][1] == groups[idx][0]:
            idx -= 1
        if idx < 0:
            break  # every group is already a single position; nothing left to split
        s, e = groups[idx]
        groups[idx] = (s, e - 1)
        groups.insert(idx + 1, (e, e))

    return groups


# ---------------------------------------------------------------------------
# Payment-sequence construction per shape. Returns None if no valid sequence
# exists for this (k, shape) combination (caller tries a different k).
# ---------------------------------------------------------------------------

def build_payments(k: int, offer_total: int, rules: CreditorRules, shape: str) -> list[int] | None:
    floors = floors_for_k(k, rules)

    if shape == "even":
        if offer_total < floors[-1]:
            return None
        base, rem = divmod(offer_total, k)
        payments = [base] * k
        for i in range(k - rem, k):
            payments[i] += 1
        for i in range(k):
            if payments[i] < floors[i]:
                return None
        return payments

    if shape == "balloon":
        # Every payment except the last sits exactly at its floor (maximally
        # aggressive front-loading); the last absorbs whatever remains. The
        # final payment still must respect its own floor/tier (no balloon
        # carve-out) and stay non-decreasing relative to the prior payment.
        prefix = floors[:-1]
        last = offer_total - sum(prefix)
        if last < floors[-1]:
            return None
        if k > 1 and last < prefix[-1]:
            return None
        return prefix + [last]

    if shape == "staircase":
        groups = partition_positions(floors, rules.max_segments)
        if groups is None:
            return None
        levels: list[int] = []
        prev = 0
        for s, e in groups:
            lvl = max(max(floors[s - 1:e]), prev)
            levels.append(lvl)
            prev = lvl
        base_sum = sum(lvl * (e - s + 1) for (s, e), lvl in zip(groups, levels))
        if base_sum > offer_total:
            return None
        surplus = offer_total - base_sum
        s, e = groups[-1]
        cnt = e - s + 1
        add, rem = divmod(surplus, cnt)
        if rem != 0:
            # Can't add the surplus to the last segment as a single constant
            # level without exceeding the segment cap by one. Reject this k
            # rather than silently violating constraint 9.
            return None
        levels[-1] += add
        payments: list[int] = []
        for (s, e), lvl in zip(groups, levels):
            payments.extend([lvl] * (e - s + 1))
        return payments

    raise ValueError(f"unknown shape {shape!r}")


# ---------------------------------------------------------------------------
# Cadence dates and baseline (fee-less) balance simulation.
# ---------------------------------------------------------------------------

def cadence_dates_upto_horizon(first_payment_date: date, horizon: date) -> list[date]:
    if first_payment_date > horizon:
        return []
    months_span = (
        (horizon.year - first_payment_date.year) * 12
        + (horizon.month - first_payment_date.month)
        + 2
    )
    candidates = monthly_payment_dates(first_payment_date, max(1, months_span))
    return [d for d in candidates if d <= horizon]


def simulate_baseline(
    client: Client,
    rules: CreditorRules,
    k_dates: list[date],
    payments: list[int],
    cadence_dates: list[date],
    draft_increment: int = 0,
) -> dict[date, int]:
    """Balance AFTER each checkpoint date, simulating committed ledger entries
    plus the given creditor-payment schedule (with bank fees), but WITHOUT any
    program fee. Checkpoints = every future ledger date union every cadence
    date up to the horizon, so that fixed committed debits between cadence
    dates are correctly accounted for.
    """
    events: dict[date, tuple[int, int]] = {}

    def add(d: date, credit: int = 0, debit: int = 0) -> None:
        c, de = events.get(d, (0, 0))
        events[d] = (c + credit, de + debit)

    for e in client.ledger:
        if e.date <= client.as_of_date:
            continue
        if e.type == "credit":
            add(e.date, credit=e.amount_cents + draft_increment)
        else:
            add(e.date, debit=e.amount_cents)

    for d, amt in zip(k_dates, payments):
        add(d, debit=amt + rules.bank_fee_cents)

    for d in cadence_dates:
        events.setdefault(d, (0, 0))

    balance_after: dict[date, int] = {}
    balance = client.current_balance_cents
    for d in sorted(events):
        c, de = events[d]
        balance = balance + c - de
        balance_after[d] = balance
    return balance_after


def place_fee_greedy(
    balance_after: dict[date, int],
    cadence_dates: list[date],
    total_fee: int,
) -> tuple[dict[date, int], bool]:
    """Front-load the program fee across cadence dates via water-filling:
    at each date, take the maximum amount that keeps the (fee-adjusted)
    balance non-negative at that date and every later checkpoint.

    The cushion mechanism below only gets exercised for checkpoints from the
    first cadence date onward, and only once fee actually starts being
    placed. A checkpoint strictly before the first cadence date (or, when
    total_fee == 0, every checkpoint) never has its balance inspected by that
    mechanism at all. So the fee-less baseline balance must ALSO be checked
    directly and unconditionally: it caps every checkpoint's actual balance
    from above (fee only ever subtracts), so it must be >= 0 everywhere
    regardless of whether any fee is ever placed there.
    """
    if any(v < 0 for v in balance_after.values()):
        return {}, False

    checkpoints = sorted(balance_after)
    idx_of = {d: i for i, d in enumerate(checkpoints)}
    suffix_min = [0] * len(checkpoints)
    running = None
    for i in range(len(checkpoints) - 1, -1, -1):
        v = balance_after[checkpoints[i]]
        running = v if running is None else min(running, v)
        suffix_min[i] = running

    remaining = total_fee
    committed = 0
    fee_by_date: dict[date, int] = {}
    for d in cadence_dates:
        if remaining <= 0:
            break
        cushion = suffix_min[idx_of[d]] - committed
        f = max(0, min(remaining, cushion))
        if f > 0:
            fee_by_date[d] = f
            committed += f
            remaining -= f

    return fee_by_date, remaining == 0


def fee_curve(fee_by_date: dict[date, int]) -> list[tuple[date, int]]:
    items = sorted(fee_by_date.items())
    cum = 0
    out = []
    for d, f in items:
        cum += f
        out.append((d, cum))
    return out


def front_loads_strictly_better(a_curve: list[tuple[date, int]], b_curve: list[tuple[date, int]]) -> bool:
    """True if candidate a's cumulative-fee-by-date curve is lexicographically
    STRICTLY greater than candidate b's (a front-loads more than b). Ties
    (including the fee_total == 0 case, where both curves are empty) return
    False, so the search keeps whichever candidate it already found -- which,
    since k is tried largest-first, is the largest feasible k."""
    dates = sorted({d for d, _ in a_curve} | {d for d, _ in b_curve})

    def cum_at(curve: list[tuple[date, int]], d: date) -> int:
        val = 0
        for dd, c in curve:
            if dd <= d:
                val = c
            else:
                break
        return val

    for d in dates:
        ca, cb = cum_at(a_curve, d), cum_at(b_curve, d)
        if ca != cb:
            return ca > cb
    return False


# ---------------------------------------------------------------------------
# Part 1
# ---------------------------------------------------------------------------

def shape_for_rules(rules: CreditorRules) -> str:
    if rules.even_pays:
        return "even"
    if rules.is_ballooning_allowed:
        return "balloon"
    return "staircase"


def build_schedule_rows(
    k_dates: list[date],
    payments: list[int],
    fee_by_date: dict[date, int],
    balance_after: dict[date, int],
    rules: CreditorRules,
) -> list[ScheduleRow]:
    pay_map = dict(zip(k_dates, payments))
    all_dates = sorted(set(k_dates) | set(fee_by_date))
    rows = []
    cum_fee = 0
    for d in all_dates:
        pay = pay_map.get(d, 0)
        fee = fee_by_date.get(d, 0)
        if pay == 0 and fee == 0:
            continue
        cum_fee += fee
        bank_fee = rules.bank_fee_cents if pay > 0 else 0
        rows.append(
            ScheduleRow(
                date=d,
                creditor_payment_cents=pay,
                program_fee_cents=fee,
                bank_fee_cents=bank_fee,
                balance_cents=balance_after[d] - cum_fee,
            )
        )
    return rows


def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    horizon = client.last_draft_date
    first_payment_date = offer.first_payment_date or default_first_payment_date(client)
    total = offer_total_cents(offer)
    fee_total = program_fee_cents(offer, rules)
    shape = shape_for_rules(rules)
    k_max = min(rules.max_payments, rules.max_terms)
    cadence_dates = cadence_dates_upto_horizon(first_payment_date, horizon)

    best: dict | None = None
    structural_candidates: list[tuple[int, list[date], list[int]]] = []

    for k in range(k_max, 0, -1):
        k_dates = monthly_payment_dates(first_payment_date, k)
        if not k_dates or k_dates[-1] > horizon:
            continue
        payments = build_payments(k, total, rules, shape)
        if payments is None:
            continue
        structural_candidates.append((k, k_dates, payments))

        balance_after = simulate_baseline(client, rules, k_dates, payments, cadence_dates)
        fee_by_date, feasible = place_fee_greedy(balance_after, cadence_dates, fee_total)
        if not feasible:
            continue
        curve = fee_curve(fee_by_date)
        if best is None or front_loads_strictly_better(curve, best["curve"]):
            best = {
                "k_dates": k_dates,
                "payments": payments,
                "fee_by_date": fee_by_date,
                "balance_after": balance_after,
                "curve": curve,
            }

    if best is not None:
        rows = build_schedule_rows(
            best["k_dates"], best["payments"], best["fee_by_date"], best["balance_after"], rules
        )
        return Result(feasible=True, pay_shape_used=shape, schedule=rows, additional_funds=None)

    additional = compute_additional_funds(
        client, rules, structural_candidates, total, fee_total, horizon, cadence_dates
    )
    return Result(feasible=False, pay_shape_used=None, schedule=None, additional_funds=additional)


# ---------------------------------------------------------------------------
# Part 2 — minimum additional funds
# ---------------------------------------------------------------------------

def binary_search_min_nonneg(predicate, start: int = 100, cap: int = 10**12) -> int:
    """Smallest non-negative integer X for which predicate(X) is True.
    predicate must be monotonic non-decreasing in X."""
    if predicate(0):
        return 0
    lo, hi = 0, start
    while not predicate(hi):
        lo = hi
        hi *= 2
        if hi > cap:
            raise RuntimeError("no feasible amount found within search cap")
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if predicate(mid):
            hi = mid
        else:
            lo = mid
    return hi


def compute_additional_funds(
    client: Client,
    rules: CreditorRules,
    structural_candidates: list[tuple[int, list[date], list[int]]],
    total: int,
    fee_total: int,
    horizon: date,
    cadence_dates: list[date],
) -> AdditionalFunds:
    if not structural_candidates:
        reason = "no valid payment structure exists for any k under these creditor rules, independent of funding"
        return AdditionalFunds(
            lump_sum=FundsOption(amount_cents=0, within_guardrail=False, reason=reason, date=None),
            monthly_increment=FundsOption(
                amount_cents=0, within_guardrail=False, reason=reason, num_drafts=0
            ),
        )

    earliest_date = client.as_of_date + timedelta(days=1)
    if earliest_date > horizon:
        earliest_date = horizon

    num_drafts = sum(1 for e in client.ledger if e.type == "credit" and e.date > client.as_of_date)
    last_cadence = cadence_dates[-1] if cadence_dates else None

    best_L: int | None = None
    best_X: int | None = None

    for _, k_dates, payments in structural_candidates:
        balance_after = simulate_baseline(client, rules, k_dates, payments, cadence_dates)
        min_all = min(balance_after.values())
        bal_last_cadence = balance_after[last_cadence] if last_cadence is not None else min_all
        # Injecting L at the earliest possible date shifts every subsequent
        # checkpoint balance up by exactly L (nothing else happens before it).
        # Feasibility then requires: no checkpoint ever goes negative, and the
        # full fee fits by the LAST usable cadence date (not the raw horizon
        # date -- there may be no cadence date exactly on the horizon).
        L = max(0, -min_all, fee_total - bal_last_cadence)
        if best_L is None or L < best_L:
            best_L = L

        if num_drafts > 0:
            def feasible_X(x: int, k_dates=k_dates, payments=payments) -> bool:
                ba = simulate_baseline(client, rules, k_dates, payments, cadence_dates, draft_increment=x)
                _, feasible = place_fee_greedy(ba, cadence_dates, fee_total)
                return feasible

            X = binary_search_min_nonneg(feasible_X)
            if best_X is None or X < best_X:
                best_X = X

    assert best_L is not None
    lump_guard = round_half_up(0.65 * total)
    lump_within = best_L <= lump_guard
    lump_reason = "" if lump_within else f"lump sum {best_L} exceeds guardrail of 65% of offer total ({lump_guard} cents)"
    lump_opt = FundsOption(amount_cents=best_L, within_guardrail=lump_within, reason=lump_reason, date=earliest_date)

    if best_X is None:
        inc_opt = FundsOption(
            amount_cents=0, within_guardrail=False, reason="no future drafts exist to increase", num_drafts=0
        )
    else:
        inc_guard = max(10000, round_half_up(0.40 * client.draft_amount_cents))
        inc_within = best_X <= inc_guard
        inc_reason = (
            "" if inc_within
            else f"increment {best_X} exceeds guardrail of max($100, 40% of draft) = {inc_guard} cents"
        )
        inc_opt = FundsOption(amount_cents=best_X, within_guardrail=inc_within, reason=inc_reason, num_drafts=num_drafts)

    return AdditionalFunds(lump_sum=lump_opt, monthly_increment=inc_opt)
