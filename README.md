# Settlement Feasibility & Fee Engine — Take-home

Welcome, and thanks for taking the time. The full problem is in
[`ASSIGNMENT.md`](./ASSIGNMENT.md). This README is just orientation.

## The task in one line

Given a client's escrow account, a settlement offer, and a creditor's rules,
decide whether the offer is affordable (and schedule it, collecting our fee as
early as allowed) or — if not — compute the minimum extra funding needed.

## Setup

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
```

## Layout

```
hiring_takehome/
├── ASSIGNMENT.md            # full specification — read this
├── feasibility/
│   ├── models.py            # data models, JSON loaders, date/EOM helpers (provided)
│   └── engine.py            # >>> implement evaluate_offer here <<< (+ Result shape)
├── cases/                   # four example cases (client.json / offer.json / creditor_rules.json)
│   ├── case1_feasible_even
│   ├── case2_infeasible_minima
│   ├── case3_balloon
│   └── case4_tiers
├── tests/
│   ├── test_smoke.py        # scaffolding sanity tests (pass out of the box)
│   └── test_cases.py        # example expectations — make these pass, then add your own
├── run.py                   # python run.py cases/<case>
└── requirements.txt
```

## Run

```bash
# evaluate a single case (prints the Result as JSON)
python run.py cases/case1_feasible_even

# tests
pytest -q
```

Out of the box, `tests/test_smoke.py` passes and `tests/test_cases.py` fails —
the latter is your target. Go beyond those four cases with your own tests.

## What to submit

Your implementation, your tests, and a short README section describing:
- your approach and the alternatives you considered,
- **your interpretation of the payment shapes** (even / staircase / balloon — we
  left these loosely defined on purpose),
- assumptions you made, and known edge cases / limitations.

Budget ~5–6 hours. Prefer a correct, well-tested core over breadth. When in
doubt, write down your assumption and keep going.

---

## Design writeup

### The core framing

The creditor-payment **amounts** (how many payments `k`, and each payment's
cents value) turn out to be pure combinatorics driven by the creditor rules
(floors, tiers, token-pays, segments, exact-sum) — they don't depend on the
client's cash flow at all. **Only the timing of program-fee collection**
depends on cash flow. That split is the whole architecture:

1. **Structure layer** (`build_payments` in `feasibility/engine.py`) — for a
   candidate `k`, build the cheapest legal non-decreasing payment sequence.
2. **Cash layer** (`place_fee_greedy`) — given that fixed sequence, decide
   *when* to collect the (fixed-total) program fee so it lands as early as
   possible without ever taking the balance negative.

### What "collect the fee as early as possible" means, algorithmically

I read it as: **maximize the cumulative fee collected as of every date,
compared lexicographically** (maximize it as of the earliest date first;
among ties, maximize as of the next date; and so on). Concretely, two
candidate schedules are compared by their *cumulative-fee-by-date curves*:
walk the union of their dates in order, and the first date where the curves
differ decides the winner (higher cumulative fee = more front-loaded). See
`fee_curve` / `front_loads_strictly_better` in `engine.py`.

Given a **fixed** payment schedule, the optimal fee placement under this
comparator is a greedy "water-filling" pass (`place_fee_greedy`): at each
cadence date, take the maximum fee amount that won't push the balance
negative at that date *or any later date up to the horizon*, using the
minimum of the fee-less ("baseline") balance over the remaining suffix as the
safety ceiling. Formally, if `committed` is the fee already placed on earlier
dates, the amount taken at date `d` is
`max(0, min(remaining_fee, suffix_min_baseline(d) - committed))`.
This is provably optimal for a fixed payment schedule (an exchange argument:
if any earlier date still had slack while a later date held fee, moving fee
earlier only raises the curve) and it doubles as the feasibility test itself
— the schedule is feasible iff this pass fully places the fee by the last
cadence date on or before the horizon.

I explicitly check the fee-less baseline's non-negativity **unconditionally**
(`if any(v < 0 ...)` in `place_fee_greedy`), not just via the water-filling
loop — a case with `program_fee_pct = 0.0` (like `case3_balloon`) has nothing
to place, so the loop would otherwise never inspect the balance at all and
could report a negative-balance schedule as "feasible."

### Choosing `k`

Rather than assume "more installments is always better" (it isn't always
even *feasible* — see the `max_segments = 1` edge case below), I brute-force
every `k` from `min(max_payments, max_terms)` down to `1`, build a candidate
for each (skipping ones that don't fit the horizon or can't satisfy the
floors/segments/exact-sum constraints), and rank the survivors with the same
comparator used for fee placement. Ties (e.g. `program_fee_pct = 0.0`, where
every candidate's fee curve is empty) keep the **first** — i.e. largest —
`k` found, rather than an arbitrary later one. `k` is small in every
realistic case, so this is computationally free.

### Shape interpretation (even / staircase / balloon)

The shape is **determined by the creditor flags**, not chosen freely per the
objective, because one shape always weakly dominates whenever it's legal:

- `even_pays = true` → **even**. All payments equal (remainder cents pushed
  onto the *latest* positions, kept non-decreasing). `k` is still searched
  via the brute force above; floors/tiers/token-pays still apply (the
  assignment lists them as unconditional binding constraints, and `even_pays`
  isn't called out as an exception).
- `is_ballooning_allowed = true` (and not even) → **balloon**. Every payment
  except the last sits *exactly* at its own position's floor (the most
  aggressive front-loading possible — `min_payment_tiers`/token-pay bumps
  apply per-position, individually, with no segment cap since `max_segments`
  is explicitly ignored here); the last payment absorbs whatever remains. I
  read constraint 4 (floors) as unconditional, so the final balloon payment
  must *also* respect its own floor/tier — if the remainder would fall short
  of that floor, that `k` is rejected and a smaller `k` is tried.
  Ballooning weakly dominates a segment-capped staircase for this objective
  (it's the `max_segments >= k` case of the staircase construction below),
  so whenever it's legal I always use it.
- Neither flag → **staircase**, built as described next.

### Staircase construction and `max_segments`

Since the sequence must be non-decreasing, any set of positions sharing one
payment level must be a *contiguous* block — so "at most `max_segments`
distinct levels" is really "partition the `k` positions into at most
`max_segments` contiguous groups." I build the partition in three steps
(`partition_positions`):

1. Start from the **natural tier boundaries** — the points where
   `min_payment_tiers` (or token-pay exhaustion) actually step the floor up.
2. If there are more natural groups than `max_segments` allows, **merge from
   the right**. Merging always means paying some early-in-the-merged-range
   positions more than their bare floor, and merging *late* groups only
   inflates already-larger, already-late payments — merging early groups
   would inflate early ones instead, which is exactly what we're trying to
   avoid.
3. If there's **spare segment budget** left over (more segments allowed than
   natural groups), keep splitting the *tail* group into a smaller final
   group — down to a single position if the budget allows. This matters: with
   `min_payment_tiers = [[7, 5000]]`, `max_token_pays = 6`, `max_segments = 3`
   and `k = 12`, using only the 2 natural groups gives `[2500]*6 + [7500]*6`,
   but spending the 3rd segment on isolating position 12 alone gives
   `[2500]*6 + [5000]*5 + [20000]` — strictly more front-loaded, since
   position 7 now sits at its bare floor (5000) instead of an inflated
   average (7500). See `test_extra_segment_budget_isolates_the_surplus`.

Every group's level is the max of its positions' floors and the previous
group's level (so it's always non-decreasing and floor-respecting), and the
final group absorbs whatever surplus (`offer_total - sum of floor levels`) is
left, as a single flat bump. If that surplus doesn't divide evenly across the
final group's positions (this can only happen when segment budget is too
tight to isolate the tail down far enough), I reject that `(k, shape)` rather
than silently using one more distinct level than `max_segments` allows — the
`k` search then tries a different `k`. See
`test_max_segments_one_forces_fallback_to_a_divisible_k`.

### Token pays and tiers

Both are folded into a single per-position `floor(i)` function
(`position_floor`). The key observation: in **any** valid non-decreasing
schedule, the set of payments sitting *exactly* at `min_payment_cents` must
form a **prefix** of the sequence — you can't rise above the global minimum
and then dip back down to it later. So "at most `max_token_pays` payments may
equal the base minimum" is exactly equivalent to "position `i` may sit at the
base minimum only if `i <= max_token_pays`; beyond that, it must strictly
exceed it (by at least one cent)." Tiers simply raise the floor further and
take priority once they're active (position 7 onward in `case4_tiers`, for
example, is governed by the tier, not the token-pay rule). This one function
is shared, unmodified, by the even/staircase/balloon construction and by the
non-decreasing/floor validity checks.

### Part 2 — minimum additional funds

The payment **structure** doesn't depend on available cash (see "core
framing" above), so Part 2 reuses the exact same `k`-search to enumerate every
*structurally* valid `(k, payments)` candidate (ignoring cash-flow
feasibility this time), computes the minimum extra funds needed for each, and
reports the best (smallest) result across candidates — independently for the
lump sum and the increment, since they can call for different `k`.

- **Lump sum**: closed form, not search. Injecting `L` at the earliest
  modifiable date (`as_of_date + 1 day`) shifts every later checkpoint's
  balance up by exactly `L` uniformly (nothing else happens before it), so
  feasibility reduces to two linear conditions: the balance must never go
  negative (`L >= -min_all_baseline`), and the full fee must fit by the
  **last cadence date on or before the horizon** (`L >= fee_total -
  balance_at_last_cadence`) — not the raw horizon calendar date, which may
  fall after the last available cadence date and make cash "arrive" too late
  to actually be usable for fee collection (this distinction is exactly what
  makes `case2_infeasible_minima`'s expected numbers come out right: the
  horizon is `2026-05-01`, but the last usable cadence date is
  `2026-04-30`). So: `L = max(0, -min_all, fee_total - balance_at_last_cadence)`.
- **Monthly increment**: binary search (with exponential bound-doubling),
  reusing the exact same feasibility check as Part 1, since a per-draft
  increment doesn't shift the balance trajectory uniformly (its effect
  compounds with the number of drafts already received), so no equally
  simple closed form applies there.

Guardrails are then applied to whichever minimum was found, per the
assignment's formulas, with a `reason` string on failure.

### Assumptions

- **`Offer.current_balance_cents` → `creditor_balance_cents`.** ASSIGNMENT.md
  states this rename explicitly, but the shipped `models.py` and all four
  `cases/*/offer.json` fixtures still used the old key. Since this is called
  out as a hard (non-ambiguous) requirement rather than part of the
  open-ended shape problem, I renamed the field and the fixtures to match,
  rather than keeping the old name for compatibility.
- **Rounding.** `round()` in Python is round-half-to-even; I replaced
  `offer_total_cents` / `program_fee_cents` in `models.py` with a
  `Decimal`-based round-half-up implementation, per ASSIGNMENT.md 3.
- **The lump-sum injection date** is reported as `as_of_date + 1 day` — the
  earliest date the ledger is "modifiable future" per the client model.
  Nothing happens between `as_of_date` and the first real event, so this is
  equivalent to placing it on any other date in that gap; I just report the
  earliest one, since "an earlier lump is weakly more useful."
- **All ledger `credit` entries are drafts.** ASSIGNMENT.md states "the
  credits in the ledger *are* the drafts," so the monthly-increment's `N` is
  simply the count of `credit` entries dated after `as_of_date`; there's no
  separate signal to distinguish a draft credit from some other kind.
- **No fee-only dates are fabricated unless needed.** Fee-only cadence dates
  beyond the last creditor payment are only introduced when the greedy
  placement still has fee left over after the `k` creditor-payment dates —
  consistent with "collect as early as possible," this only happens when the
  early cushion genuinely isn't enough.
- **A `max_segments` violation rejects that `k` outright, rather than being
  allowed to slip.** If the staircase's final segment needs a surplus that
  doesn't divide evenly across its positions under the current
  `max_segments` (see "Segment-cap rounding rejection" below), I treat that
  `(k, shape)` combination as infeasible and let the `k`-search try a
  different `k`, instead of silently using one more distinct payment level
  than the creditor rule allows. Constraint 9 is listed alongside the other
  binding constraints in ASSIGNMENT.md §5 with no "soft cap" language, so I
  read it as equally non-negotiable — correctness over completeness: a
  `k` that violates the rule is worse than a `k` that isn't offered at all.

### Known edge cases / limitations

- **No structurally valid `k` at all** (e.g. `offer_total < min_payment_cents`
  even at `k = 1`, so no non-decreasing floor-respecting sequence can ever
  sum to it) is not something additional funds can fix — money doesn't change
  the combinatorics. This case is handled (`compute_additional_funds` returns
  a clear `reason` instead of crashing); none of the four provided fixtures
  hit it (`k = 1` is trivially achievable whenever `offer_total >=
  min_payment_cents(1)`), but it's covered by a synthetic test —
  `test_no_structural_schedule_reports_a_clear_reason`.
- **Segment-cap rounding rejection.** As described above, if the final
  segment's required surplus doesn't divide evenly across its positions
  under the current `max_segments`, that `(k, shape)` is rejected outright
  rather than silently using one extra distinct level. In principle a
  differently-partitioned (still ≤ `max_segments`) solution might exist that
  I'm not searching for; I judged the extra search complexity not worth it
  for how rarely this bites in practice, since the `k`-search already tries
  every payment count.
- **Part 2's `k` for lump vs. increment can differ** — the two are optimized
  independently, since a smaller `k` might minimize one while a larger `k`
  minimizes the other. `pay_shape_used` is `null` for infeasible results per
  the output schema, so this divergence is never surfaced (or needs to be)
  in the output.
- **Fixed: `partition_positions`'s spare-segment splitting under-used the
  budget.** The tail-splitting loop only ever inspected `groups[-1]`, which
  becomes a fresh singleton after one split and can never be split again —
  so with, say, 2 natural floor groups and `max_segments = 4`, it split the
  tail exactly once instead of the two times the spare budget allowed
  (`[(1,3),(4,7),(8,8)]` instead of `[(1,3),(4,6),(7,7),(8,8)]`). Fixed to
  repeatedly find the rightmost *non-singleton* group. Because
  `build_payments` always assigns 100% of the surplus to the last group, and
  the first split already isolates that group to a singleton, this bug never
  actually changed any `payments` output (verified by diffing the old and
  fixed partitioning across many `offer_total`s) — but it violated the
  partitioning function's own documented contract, so it's fixed regardless
  and now covered directly by
  `test_partition_positions_uses_the_full_segment_budget`.

---

## Requirement-by-requirement audit

Before calling this done, I traced every requirement in `ASSIGNMENT.md` to
where it's implemented and which test(s) exercise it — not just "does the
happy path work," but "is every branch actually reached by a test." This
caught one real bug (the `partition_positions` segment-budget issue above)
and, more usefully, ten code paths that were *correct but silently untested*
— fixed by adding targeted tests rather than by changing behavior.

**Result: 30/30 tests passing** (`tests/test_cases.py` + `tests/test_shapes.py`),
covering every row marked ✅ below.

### Conventions

| Requirement | Implementation | Test | Status |
|---|---|---|---|
| Money in integer cents; dates as calendar dates | `models.py` dataclasses | `test_smoke.py` loader tests | ✅ Pass |
| Round-half-up explicitly (not language default) | `models.py` `round_half_up()`, used by `offer_total_cents`/`program_fee_cents` | `test_round_half_up_breaks_ties_away_from_zero`, `test_offer_total_rounds_a_true_half_cent_up` | ✅ Pass — added because no fixture percentage happened to land on an exact half-cent |
| Same-day: all credits before all debits | `engine.py::simulate_baseline` (credit/debit accumulated separately per date, netted once) | `test_same_day_credit_before_debit` | ✅ Pass |
| `current_balance_cents` baked in as of `as_of_date`; later entries are the modifiable future | `simulate_baseline`'s `if e.date <= client.as_of_date: continue` | `test_ledger_entries_on_or_before_as_of_date_are_ignored` | ✅ Pass — added; no other test's ledger had an entry that old, so the skip branch had never actually fired |
| Draft schedule: ledger credits *are* the drafts; debits are fixed | Engine trusts the ledger as-is, never regenerates drafts from `draft_day` | Implicit in every test | ✅ Pass (by design — nothing to violate) |
| Payment cadence defaulting / EOM / mid-month clamping | `models.py` (provided scaffolding) | `test_smoke.py` cadence tests | ✅ Pass |

###  Binding constraints

| # | Requirement | Implementation | Test | Status |
|---|---|---|---|---|
| 1 | Consecutive dates from `first_payment_date`, `1≤k≤min(max_payments,max_terms)`, all ≤ horizon | `evaluate_offer`'s `k`-search | `test_horizon_caps_k_below_max_payments`; the `min()` specifically: `test_k_capped_by_the_tighter_of_max_terms_and_max_payments` | ✅ Pass — added; all four fixtures set `max_terms == max_payments`, so `min()` was never the binding one before |
| 2 | Exact sum = `offer_total` | `build_payments` | `_assert_generic_schedule_invariants` (case1/3/4) | ✅ Pass |
| 3 | Non-decreasing | `build_payments` | Same | ✅ Pass |
| 4 | Floors = max(base min, token-pay rule, tiers) | `position_floor` | `test_token_pay_floor_bumps_after_limit`, `test_tier_dominates_token_pay`, `test_multiple_tiers_step_up_in_order`, `test_staircase_respects_token_pay_exhaustion`, case4 | ✅ Pass — multi-tier case added; the fixtures only ever used a single-tier list |
| 5 | Bank fee on payment dates only, never fee-only | `build_schedule_rows` | `_assert_generic_schedule_invariants`, `test_fee_only_cadence_date_beyond_last_creditor_payment` | ✅ Pass — added; no prior test produced an actual fee-only *row* to check against |
| 6 | Fee: (a) none before first payment date, (b) fully collected by horizon | `cadence_dates_upto_horizon`, `place_fee_greedy` | (a) generic invariants, worked example; (b) case2 (horizon vs. last-cadence-date distinction), fee-only-date test | ✅ Pass |
| 7 | Even pays, remainder to latest | `build_payments` "even" branch | case1 + non-decreasing check | ✅ Pass |
| 8 | Balloon only when allowed | `shape_for_rules` | case3 | ✅ Pass |
| 9 | ≤ `max_segments` distinct levels | `partition_positions` | case4, `test_extra_segment_budget_isolates_the_surplus`, `test_max_segments_one_forces_fallback_to_a_divisible_k`, `test_partition_positions_uses_the_full_segment_budget` | ✅ Pass — the bug caught in review, now fixed and regression-tested |
| 10 | Full simulation, balance ≥0 always, nothing past horizon | `simulate_baseline` + unconditional non-negativity check in `place_fee_greedy` | All feasible-case tests, worked example (hits exactly $0) | ✅ Pass |

### §6 — Objective / shape

| Requirement | Implementation | Test | Status |
|---|---|---|---|
| Fee collected as early as possible | `place_fee_greedy` water-fill | `test_worked_example_front_loads_fee_and_hits_zero`, case1 | ✅ Pass |
| `even_pays` → equal, best `k` chosen | `k`-search + comparator | case1 | ✅ Pass |
| `is_ballooning_allowed` → balloon shape | Same | case3, `test_balloon_falls_back_to_smaller_k_when_tier_floor_blocks_it` | ✅ Pass |
| Neither → staircase w/ `max_segments` | Same | case4 | ✅ Pass |
| `pay_shape_used` reported correctly | `Result.pay_shape_used` | All shape tests | ✅ Pass |
| Balloon interaction with token-pays / tiers | `build_payments` "balloon" branch (per-position floors, final payment still floor-checked) | `test_balloon_respects_token_pay_exhaustion`, `test_balloon_rejects_final_payment_below_tier_floor` | ✅ Pass — added; case3 has neither tiers nor a tight token-pay budget, so this was previously untested |

### §7/§9 — Part 1 output shape

| Requirement | Implementation | Test | Status |
|---|---|---|---|
| Per-row: date, creditor payment, program fee, bank fee, balance | `build_schedule_rows`, `ScheduleRow` | All feasible tests + `run.py` inspection against §9's worked example | ✅ Pass |
| `Result.to_dict()` exact JSON shape | Provided, unmodified | `test_smoke.py::test_result_serialization_roundtrip` | ⚠️ **Thin** — only the infeasible/`null` branch is asserted directly; the feasible branch (schedule rows → dicts) is only exercised indirectly via `run.py` producing readable JSON, not a direct dict-equality assertion. Low risk (simple, static logic), but a real gap in "test the exact contract" terms. |

### §8 — Part 2

| Requirement | Implementation | Test | Status |
|---|---|---|---|
| Lump sum: smallest `L`, date ≤ horizon | Closed form in `compute_additional_funds` | case2 (`10000`) | ✅ Pass |
| Monthly increment: smallest `X`, `N` future drafts | `binary_search_min_nonneg` | case2 (`2500`, `N=5`) | ✅ Pass |
| Lump guardrail (reject if `>65%` of offer total) | `compute_additional_funds` | `test_part2_guardrails_can_fail` | ✅ Pass |
| Increment guardrail (reject if `>max($100,40%)`) | Same | Same | ✅ Pass |
| No structurally valid `k` at all | `compute_additional_funds`'s empty-candidates branch | `test_no_structural_schedule_reports_a_clear_reason` | ✅ Pass — added; this branch was written defensively but never actually reached before |
| Zero future drafts (`N=0`) | `compute_additional_funds`'s `best_X is None` branch | *(none)* | ❌ **Missing** — requires a degenerate input (`last_draft_date <= as_of_date`, i.e. the entire draft schedule already elapsed), which sits at the edge of what the input model normally describes. Judged low-value to force a test for; noted rather than silently skipped. |

### §10 — Deliverables

| Requirement | Status |
|---|---|
| `python run.py cases/<case>` runs | ✅ Verified for all four cases |
| README: approach, shape/balloon interpretation, assumptions, edge cases | ✅ This document |
| Tests: even/staircase/balloon, token-pay/tier, `max_segments`, exact-sum, same-day + exact-$0, horizon, fee-before-first-payment, both Part 2 minima | ✅ All present |

### Open items

Two things this audit surfaced that are *not* fixed, by choice:

1. **`Result.to_dict()`'s feasible branch has no direct assertion.** Low
   priority — the logic is a straightforward dict comprehension with no
   branching — but a stricter test suite would assert the serialized dict
   shape directly rather than relying on `run.py` producing valid JSON.
2. **Zero-future-drafts (`N=0`) is unexercised.** Requires an input at the
   edge of the documented model (a client whose entire draft schedule has
   already elapsed as of `as_of_date`); the code path exists and looks
   correct on inspection, but isn't test-verified.
