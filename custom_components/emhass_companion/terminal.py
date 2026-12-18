"""Decide the battery's end-of-horizon SOC target.

EMHASS pins the battery's end-of-horizon SOC to whatever ``soc_final`` a
request carries (softly from 0.18: deviation is penalised far above the
dearest import slot, so the target is honoured whenever physics allows). Its
API has no way to say "you decide" -- a terminal condition is always the
caller's job -- so this module is where the companion decides what stored
energy is worth having when the known world ends.

Optimized mode is governed by one rule (:func:`_shadow_centred`, Test 8):

    **Plan the whole window that can be seen -- the horizon and the 24 h past
    it -- and take the SOC that plan holds when the horizon runs out.**

The horizon is whatever the user set (6 to 48 h); the lookahead is always one
day beyond it, so a 48 h horizon plans 72 h and pins hour 48.

The pin exists only because EMHASS's horizon stops at its end, so it is the
one channel through which knowledge of what follows reaches the last step. Given that,
the honest answer is not a rule about what stored energy ought to be worth: it
is the SOC an optimisation over everything visible actually passes through.
Everything a heuristic here would have asserted -- carry the night, buy the
trough, leave room for the sun -- falls out of the arithmetic where it is true
and does not where it is not.

What a solver cannot do is decline to believe its inputs, and past the
day-ahead close half the window is yesterday's curve copied forward. So a
guessed price keeps its *level* and loses its *shape*
(:func:`_flatten_guesses`): the plan still knows that energy will be needed and
will cost roughly what it costs today, and has nothing left to arbitrage. That
is this module's oldest discipline in a new form -- see :func:`_sale_credit`,
which refuses the same trade by refusing to price it.

The rules it replaced are kept for the backtest, and the asymmetry they were
built on still holds: arriving short means importing across a night at
``spot x multiplier + adder`` while the cheap way to fill a battery, sunlight,
is hours away; arriving heavy costs at most a spread. Where the plan is
indifferent this rule takes the middle of the flat and then a little under it,
because the backtest found the perfect-foresight pin sitting below the top of
the flat far more often than above it.

Everything here is pure computation on :class:`~.models.Series`; fetching them
is the coordinator's job.

Candidates
----------

There is no ground truth for a terminal-value heuristic by inspection, so the
rules are ranked by backtest (``tools/end_soc_bench``), which replays every
entry in :data:`CANDIDATES` against years of this house's own history and
scores each against a perfect-foresight dispatch. Only the one named by
:data:`ACTIVE_CANDIDATE` is computed at run time and reaches EMHASS; the rest
stay registered so the backtest can keep comparing against them.

Adding another is three lines: write ``_my_idea(tail) -> EndSocDecision``, add
``_Candidate("my_idea", "Test 9 -- my idea", _my_idea)`` to :data:`CANDIDATES`,
run the backtest, and point :data:`ACTIVE_CANDIDATE` at it to promote it.

A candidate's *key* names it in every backtest report, so improvements go in as
a new candidate rather than as a change to an old one, and a retired number is
never reused.
Tests 1, 2 and 5 were retired on 2026-08-12 after a backtest over 685 real days
of this house (8106 decisions, priced against a perfect-foresight dispatch)
found all three dominated by Test 4 in every season -- Test 1 returned the same
number as Test 4 on 79% of runs and a worse one on the rest, Test 2 emptied the
battery before every sunny day exactly as its own docstring feared, and both of
Test 5's ideas cost money. Tests 3 (the daily-yield template it was measured
against) and 4 (night cover, beaten by Test 7 in that same backtest) followed on
2026-09-29; Test 4's helpers live on because Test 6 is built on them.

See docs/end_soc_plan.md for the full design, the live A/B numbers that
motivated it, and the backtest that settled the slate.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil, inf
from typing import Any

from .const import END_SOC_FIXED_50, END_SOC_OPTIMIZED, END_SOC_SAME_AS_START
from .models import BatteryConfig, GridConfig, Series

# How far past the horizon the heuristic looks. One day always contains the
# next night's price trough and the next solar noon, and keeps the surplus
# scan inside a single day cycle.
LOOKAHEAD: timedelta = timedelta(hours=24)

# A price at or below this percentile of the whole known buy-price series
# counts as "cheap enough to refill from the grid".
CHEAP_PERCENTILE: float = 0.25

# A PV surplus block only counts as a refill opportunity once its cumulative
# energy reaches this fraction of capacity -- a five-minute glint of sun
# through the clouds refills nothing.
SURPLUS_MATERIAL_FRACTION: float = 0.10

# A surplus block survives this much continuous deficit before it is called
# over. Passing clouds cut a solar day into fragments that are one refill
# opportunity, not several.
SURPLUS_BLOCK_GAP: timedelta = timedelta(hours=2)

# Weight given to PV inferred from the previous day's shape rather than
# forecast (see _sample_tail). Solar has huge day-to-day variance, so a
# guessed sunny day may only free part of the battery: half is enough to stop
# hoarding through a sunny spell without stranding the house when the guess is
# wrong. Deliberately one-sided -- proxied PV may lower the ceiling, never
# shorten the bridge, so sun that never came costs a partial charge rather
# than an empty battery at dawn.
PV_PROXY_CONFIDENCE: float = 0.5

# A recomputed target within this band of the previous one keeps the previous
# value: the target is a pin on the solver's endpoint, and a pin that jitters
# run-to-run makes consecutive plans thrash.
HYSTERESIS_BAND: float = 0.02

REPLENISH_SOLAR: str = "solar"
REPLENISH_CHEAP_GRID: str = "cheap_grid"
REPLENISH_NONE: str = "none"

PRICE_TAIL_KNOWN: str = "known"
PRICE_TAIL_PROXY: str = "assumed from today"
PRICE_TAIL_FORECAST: str = "forecast"
PV_TAIL_KNOWN: str = "known"
PV_TAIL_PROXY: str = "assumed from the previous day"
PV_TAIL_ZERO: str = "assumed zero"

# What decided the number, for the sensor's clamped_by attribute.
BOUND_NIGHT_COVER: str = "night_cover"
BOUND_SALE: str = "profitable_sale"
BOUND_PRICED_LIFT: str = "priced_lift"
BOUND_RESERVE: str = "reserve"
BOUND_RANGE: str = "range"
BOUND_HYSTERESIS: str = "hysteresis"

# Why the cover was carried whole rather than sold down, for the sensor.
SALE_NO_SELL_PRICE: str = "no sell price available"
SALE_PRICES_UNPUBLISHED: str = "overnight prices not published yet"
SALE_NO_MARGIN: str = "no spread worth the round trip"

# Where the load series came from, for the sensor -- this module cannot tell
# on its own, since a borrowed series looks like any other. See
# coordinator.EmhassCoordinator._load_for_terminal.
LOAD_SOURCE_PROFILE: str = "own forecast"
LOAD_SOURCE_LAST_PLAN: str = "borrowed from last plan"

TEST_PRICED_COVER: str = "priced_cover"
TEST_SHADOW_PLAN: str = "shadow_plan"
TEST_CENTRED: str = "shadow_centred"

# One day, the lag every proxy in this module reaches back by and the length of
# the lookahead. Named because two candidates read that lag *backwards* to
# recover what the horizon looked like.
DAY: timedelta = timedelta(hours=24)

# --- the shadow plan's solver ------------------------------------------------

# SOC levels the shadow plan discretises the usable span into. 33 puts a level
# every ~2.5% (550 Wh on a 22 kWh battery), finer than a soft pin is ever
# honoured to, and keeps the whole solve inside a tenth of a second in pure
# Python on a Raspberry Pi.
SOC_LEVELS: int = 33

# Ceiling for the adaptive level count. A jump is a whole number of levels, so
# when one step moves less energy than one level (a big battery behind a small
# inverter, or short steps) every jump is blocked and the plan cannot move at
# all. The solver adds levels until one level fits inside one step's energy,
# never fewer than :data:`SOC_LEVELS` and never more than this.
MAX_SOC_LEVELS: int = 129

# Both tolerances below are kWh per :data:`TOLERANCE_REFERENCE_WH` of battery,
# valued at the window's typical import price (:func:`_price_scale`), not money:
# a fixed money band is ten times wider in EUR than in the SEK it was tuned in,
# and called a 20-100% band "flat" on an 11 kWh battery at 0.25 EUR/kWh. Scaling
# with capacity keeps the band the same width in SOC for any battery size. The
# backtest house has 22 kWh and a typical buy price of ~1 SEK/kWh, so the tuned
# values carry over unchanged there.
TOLERANCE_REFERENCE_WH: float = 22_000.0

# Band inside which two pins are the same answer (Test 7).
PIN_TOLERANCE: float = 0.05

# Band inside which Test 8 calls two pins equivalent and takes the middle of
# them. Flat between 0.5 and 1.0 in the backtest (mean regret 0.77-0.78 against
# 0.93 for Test 7); past 2 it starts to give the gain back.
CENTRE_TOLERANCE: float = 0.75

# SOC Test 8 then takes off the middle of that band. Mean regret 0.77 -> 0.72 over
# 685 days, better in 26 of 27 months; the gain flattens by 0.075 while the worst
# single decision keeps growing (13 -> 15 -> 17 SEK at 0, 0.05, 0.10).
CENTRE_SHIFT: float = 0.05

# How far a reconstructed import tariff may miss the tail's own prices before
# it stops being believed, as a fraction of the mean price.
FIT_TOLERANCE: float = 0.01

PRICE_MODEL_TARIFF: str = "tariff recovered from sell prices"
PRICE_MODEL_SUPPLIED: str = "horizon prices read from the supplied series"
PRICE_MODEL_UNTRUSTED: str = "tariff not recoverable; horizon prices treated as guessed"


@dataclass(slots=True)
class EndSocDecision:
    """A chosen end-of-horizon SOC and the explanation it needs to be trusted."""

    soc: float
    """Final fraction in [0, 1], all clamps applied."""
    reason: str
    """One human sentence for the sensor state's tooltip-level story."""
    details: dict[str, Any] = field(default_factory=dict)
    """Structured attributes for the End SOC target sensor."""


def annotate_final_reward(
    decision: EndSocDecision, factor: float, *, sent: bool, min_version: str
) -> None:
    """Say on the End SOC sensor whether the target is a floor or an aim.

    With a reward factor sent, EMHASS keeps energy above ``soc_final`` when it
    beats selling it, so the target is the least the plan ends at, not where it
    ends. A factor that is set but not sent (backend too old) is flagged as
    inert rather than raised as a fault: it is a tuning knob.
    """
    if factor <= 0:
        return
    if sent:
        decision.details["reward_factor"] = round(factor, 4)
        decision.reason = (
            f"{decision.reason} At least this: leftover energy is valued at "
            f"{factor:.0%} of the last import price, so the plan may end higher."
        )
    else:
        decision.details["reward_inactive"] = f"needs EMHASS {min_version}"


@dataclass(slots=True)
class _Sample:
    """One timestep of the world past the horizon."""

    when: datetime
    pv_w: float
    """Effective PV: forecast where forecast, else the discounted proxy, else 0."""
    pv_proxied: bool
    """True when ``pv_w`` is the previous day's shape rather than a forecast."""
    load_w: float
    price: float | None
    price_proxied: bool = False
    """True when ``price`` is yesterday's curve rather than a published one.
    Per-sample, not per-tail: at 18:00 the first half of the coming night is
    published and the second half is not, and a rule that may only act on
    published prices has to be able to tell those two halves apart."""
    sell: float | None = None
    sell_proxied: bool = False
    """True when ``sell`` is yesterday's curve rather than a published one."""


@dataclass(slots=True)
class _Block:
    """A run of timesteps where PV exceeds load."""

    start: datetime
    energy_wh: float
    proxied: bool


@dataclass(slots=True)
class _Tail:
    """The world past the horizon, sampled once and shared by every candidate."""

    battery: BatteryConfig
    grid: GridConfig
    soc_init: float
    now: datetime
    horizon_end: datetime
    step: timedelta
    samples: list[_Sample]
    blocks: list[_Block]
    cheap_threshold: float
    material_wh: float
    pv: Series
    sell: Series
    buy: Series
    price_proxied: bool
    price_forecast: bool
    """True when some tail price came from the price forecast, past the real source."""
    pv_proxied: bool
    pv_unknown: bool
    load_source: str
    memo: dict[str, Any] = field(default_factory=dict)
    """Work one candidate has done that another can reuse, e.g. the shadow solve."""

    @property
    def step_hours(self) -> float:
        return self.step.total_seconds() / 3600

    @property
    def reserve(self) -> float:
        """The user's comfort floor -- ``soc_target``, in its natural meaning."""
        return self.battery.soc_target

    def clamp(self, soc: float) -> float:
        return min(max(soc, self.battery.soc_min), self.battery.soc_max)

    def last_block(self, *, proxied: bool | None = None) -> _Block | None:
        """The last surplus block big enough to count as a refill.

        Where the backward walk in :func:`_required_soc` stops. Past the final
        sun the lookahead can see, every remaining hour is darkness with no
        visible end -- an artefact of the window, not a real night, and one
        that would otherwise propagate back and demand cover for it.
        """
        return next(
            (
                block
                for block in reversed(self.blocks)
                if block.energy_wh >= self.material_wh
                and (proxied is None or block.proxied is proxied)
            ),
            None,
        )

    def first_cheap(self) -> datetime | None:
        for sample in self.samples:
            if sample.price is not None and sample.price <= self.cheap_threshold:
                return sample.when
        return None

    def deficit_until(self, until: datetime | None) -> float:
        """Energy the battery must supply before ``until``, in Wh.

        Proxied PV counts as darkness: this is the number that keeps the
        battery from running out, and it is not shortened on a guess about
        the weather.
        """
        total = 0.0
        for sample in self.samples:
            if until is not None and sample.when >= until:
                break
            pv_w = 0.0 if sample.pv_proxied else sample.pv_w
            total += max(0.0, sample.load_w - pv_w) * self.step_hours
        return total / (self.battery.discharge_efficiency or 1.0)


@dataclass(frozen=True, slots=True)
class _Candidate:
    """One way of choosing the end SOC, run in parallel with the others."""

    key: str
    label: str
    compute: Callable[[_Tail], EndSocDecision]


def decide_end_soc(
    *,
    mode: str,
    soc_init: float,
    battery: BatteryConfig,
    now: datetime,
    horizon_end: datetime,
    step: timedelta,
    pv: Series | None,
    load: Series | None,
    buy_price: Series | None,
    sell_price: Series | None = None,
    grid: GridConfig | None = None,
    load_source: str = LOAD_SOURCE_PROFILE,
    previous: EndSocDecision | None = None,
    price_real_end: datetime | None = None,
) -> EndSocDecision:
    """Choose ``soc_final`` for one optimisation request.

    ``sell_price`` and ``grid`` are optional because only the priced rules use
    them: without a sell curve nothing can be sold, which the decision reports
    rather than assumes, and the grid limits only cap how fast energy could
    leave. Both absent degrades to carrying the whole cover, the safe side.

    ``previous`` is the last decision (any mode), kept by the coordinator in
    memory only -- hysteresis needs no persistence, a restart just computes
    fresh.

    ``load_source`` describes where ``load`` came from -- this module has no
    way to tell on its own, since a borrowed series looks like any other.
    Recorded verbatim into the Optimized decision's ``details["load_tail"]``
    for the sensor; callers that always supply a real forecast can ignore it.

    ``price_real_end`` is where the real price source stopped when ``buy_price``
    was stretched past it with a price forecast. Tail prices after it are
    forecast, not published, and are reported as such in ``price_tail``.
    """
    if mode == END_SOC_FIXED_50:
        target = battery.soc_target
        soc = min(max(target, battery.soc_min), battery.soc_max)
        details: dict[str, Any] = {"mode": mode}
        if soc != target:
            details["clamped_by"] = BOUND_RANGE
        return EndSocDecision(
            soc=soc,
            reason=f"Fixed at {target:.0%} by the End SOC setting.",
            details=details,
        )

    if mode != END_SOC_OPTIMIZED:
        # same_as_start, and the safe answer to a mode value from the future.
        return EndSocDecision(
            soc=soc_init,
            reason="Pinned to the start SOC by the End SOC setting.",
            details={"mode": END_SOC_SAME_AS_START},
        )

    missing = [
        name for name, series in (("load forecast", load), ("buy price", buy_price)) if not series
    ]
    if missing or battery.capacity_wh <= 0:
        if battery.capacity_wh <= 0:
            missing.append("battery capacity")
        return EndSocDecision(
            soc=soc_init,
            reason=(
                "Optimized end SOC needs a load forecast, a buy price and a "
                f"battery capacity; missing: {', '.join(missing)}. Falling "
                "back to the start SOC."
            ),
            details={"mode": mode, "fallback": ", ".join(missing)},
        )

    tail = _build_tail(
        soc_init=soc_init,
        battery=battery,
        now=now,
        horizon_end=horizon_end,
        step=step,
        pv=pv if pv else Series.empty(),
        load=load,
        buy_price=buy_price,
        sell_price=sell_price if sell_price else Series.empty(),
        grid=grid if grid is not None else GridConfig(),
        load_source=load_source,
        price_real_end=price_real_end,
    )

    active = next(candidate for candidate in CANDIDATES if candidate.key == ACTIVE_CANDIDATE)
    decision = active.compute(tail)
    decision.details.update(
        mode=END_SOC_OPTIMIZED,
        reserve=round(tail.reserve, 4),
        price_tail=_price_tail(tail),
        pv_tail=_pv_tail(tail),
        load_tail=load_source,
    )
    _annotate_reach(decision, tail)

    if (
        previous is not None
        and previous.details.get("mode") == END_SOC_OPTIMIZED
        and "fallback" not in previous.details
        and decision.soc != previous.soc
        and abs(decision.soc - previous.soc) <= HYSTERESIS_BAND
    ):
        decision.details["clamped_by"] = BOUND_HYSTERESIS
        decision.details["raw_target"] = round(decision.soc, 4)
        decision.soc = previous.soc
    return decision


# --- candidates --------------------------------------------------------------


def _priced_cover(tail: _Tail) -> EndSocDecision:
    """Test 6: buy the tail's expensive hours forward, one kWh at a time.

    Test 4 answers only *how much energy does the house physically need past
    the horizon*, and its one price mechanism (:func:`_sale_credit`) can only
    ever subtract from that answer. So it can never arrive at the pin heavier
    than the house strictly needs -- which is the trade a winter offers: a spot
    curve that runs 0.2 to 4.5 SEK/kWh inside one week, no sun to speak of, and
    a battery that can carry today's trough across tomorrow's peaks.

    This makes that an explicit merit order rather than a preference. Two
    staircases are built and cleared against each other:

    *Demand* is the tail's own deficit, hour by hour, priced by what a carried
    kWh would actually save there -- the import it displaces, but never more
    than the cheapest way the *tail itself* could have got the same kWh, which
    is buying at the lowest tail price seen so far. Sun and hours the house
    covers itself displace nothing and never enter the ladder.

    *Supply* is every way of having a kWh in the battery at the pin: a purchase
    in each published horizon hour, grossed up for charge losses and wear and
    rationed by what the charger and the connection could take in that slot,
    plus whatever already sits above the reserve at ``soc_init``, priced at the
    best thing that energy could otherwise have done inside the horizon.

    Clearing cheapest supply against dearest demand gives the kWh where value
    stops covering cost. Everything below that line is worth carrying.

    Three things the arithmetic has to get right:

    *The tariff is asymmetric.* Buy is ``1.25x spot + 0.80``, sell is bare spot,
    so every price stays on the side of the meter it belongs to.

    *Wear is not double counted.* A kWh leaves the battery exactly once whatever
    it is spent on, so discharge wear sits on both sides of every comparison
    against stored energy and cancels. Charge wear and charge losses fall only
    on the supply side, on the kWh actually bought.

    *Proxied prices may raise this rule, never lower it.* Used naively a proxied
    tail price would win a trade every day, because past the day-ahead close the
    "expensive tail hour" is a horizon hour reflected forward and the horizon's
    own trough is what would pay for it -- a curve arbitraged against itself.
    What kills that is not a rule about provenance but the alternative the same
    proxy supplies: if tomorrow looks like today then tomorrow has today's
    trough too, and buying *then* beats carrying. That is the cap the demand
    ladder applies, so a proxied hour can only earn a carry when it sits ahead
    of every trough the same proxy predicts.

    The floor is Test 4's own answer, and the backtest is why: the merit order
    standing alone, free to undercut the physical cover, scored 1.70 SEK of mean
    regret against 1.12 for the same ladder floored at Test 4. Lifting is where
    the idea pays; lowering is where Test 4 was already right.
    """
    battery = tail.battery
    capacity = battery.capacity_wh
    reserve = tail.reserve

    reset_from, kind = _cover_horizon(tail)
    cover = _required_soc(tail, reset_from=reset_from)
    sale = _sale_credit(tail, cover.binding_at, cover.energy_wh)
    floor_wh = max(0.0, cover.energy_wh - sale.energy_wh)

    horizon = _horizon_view(tail)
    # Sun resets the requirement outright, so demand stops where the cover's
    # own walk stops. A cheap grid hour does not: that is a price, and pricing
    # it against the horizon's own trough is the entire point of the ladder.
    demand = _demand_ladder(tail, stop=reset_from if kind == REPLENISH_SOLAR else None)
    supply = _supply_ladder(tail, horizon)
    ceiling_wh = max(0.0, (battery.soc_max - reserve) * capacity)
    priced_wh, marginal = _clear_ladders(demand, supply, ceiling_wh)

    carry_wh = max(floor_wh, priced_wh)
    if priced_wh > floor_wh + 1e-6:
        bound = BOUND_PRICED_LIFT
    elif sale.energy_wh > 0:
        bound = BOUND_SALE
    else:
        bound = BOUND_NIGHT_COVER

    target = reserve + carry_wh / capacity
    if target < reserve:
        target, bound = reserve, BOUND_RESERVE
    soc = tail.clamp(target)
    if soc != target or (bound == BOUND_NIGHT_COVER and cover.raw_soc > cover.soc + 1e-9):
        # A night longer than the battery is a bound that bit, and a bound that
        # bites in silence is how a heuristic gets believed for the wrong reason.
        bound = BOUND_RANGE

    details: dict[str, Any] = {
        "cover_energy_wh": round(cover.energy_wh),
        "cover_target": round(cover.soc, 4),
        "priced_energy_wh": round(priced_wh),
        "carry_energy_wh": round(carry_wh),
        "replenishment_kind": kind,
        "demand_rungs": len(demand),
        "supply_rungs": len(supply),
    }
    if cover.binding_at is not None:
        details["cover_until"] = cover.binding_at.isoformat()
    if marginal > 0:
        details["marginal_cost"] = round(marginal, 4)
    if sale.energy_wh > 0:
        details["sale_energy_wh"] = round(sale.energy_wh)
        details["sale_margin"] = round(sale.margin, 4)
        details["sale_sell_price"] = round(sale.sell_price, 4)
        details["sale_buy_price"] = round(sale.buy_price, 4)
    elif sale.blocked:
        details["sale_blocked"] = sale.blocked
    if bound != BOUND_PRICED_LIFT:
        details["clamped_by"] = bound
        details["raw_target"] = round(max(target, cover.raw_soc), 4)

    return EndSocDecision(
        soc=round(soc, 4),
        reason=_priced_reason(tail, soc, carry_wh, bound),
        details=details,
    )


def _shadow_plan(tail: _Tail) -> EndSocDecision:
    """Test 7: stop guessing the terminal condition and solve for it.

    Every other candidate is a rule about what stored energy *ought* to be worth
    at the pin. This one asks the only question with an answer: if the companion
    optimised the whole window it can see -- the horizon plus the 24 h tail
    :func:`_build_tail` already samples -- what SOC would that plan be passing
    through at the horizon's end? That SOC is the terminal condition, derived
    rather than asserted, and it is exactly what the pin is for: EMHASS's
    horizon stops at its end, so the pin is the only channel through which
    knowledge of what follows reaches the last step.

    The machinery is :func:`_solve_window`, a dynamic program over a coarse SOC
    grid: one backward pass from the far end of the tail to the pin, one forward
    pass from ``soc_init`` to the pin, and the pin is the argmin of their sum.

    Where it loses, it loses to *forecast error* rather than to a missing case
    in a rule -- which is why it also bounds what any heuristic here could
    achieve on the same information. Over 685 days of this house it beat Test 4
    by 0.26 SEK per decision overall and 0.23 in winter, on better mean, median
    and p90 in every season.

    **Cost.** 33 SOC levels (more when one step moves less energy than a level;
    see :data:`MAX_SOC_LEVELS`) over ~96 half-hour steps: about 22 ms per call on
    this Raspberry Pi 4, measured, against a whole ``decide_end_soc`` of 23 ms
    -- so the solver is essentially the entire cost of the module, once per
    optimisation cycle. Halve it by dropping :data:`SOC_LEVELS` if that ever
    stops being cheap enough.

    Within :data:`PIN_TOLERANCE` of the optimum the curve is flat and the choice
    is arbitrary, so the *highest* such pin is taken: arriving heavy costs the
    spread, arriving short costs a night at the evening tariff, and where the
    solver is indifferent the asymmetry the rest of this module is built on
    decides.
    """
    solution = _shadow_solution(tail)
    if solution is None:
        return _no_room(tail)
    return EndSocDecision(
        soc=round(solution.soc, 4),
        reason=solution.reason(solution.soc),
        details=solution.details(),
    )


@dataclass(slots=True)
class _ShadowSolution:
    """One solve of the shadow plan, shared by every candidate that reads it."""

    slots: list[_PlanSlot]
    pin: int
    notes: dict[str, Any]
    residual: float
    soc_grid: list[float]
    total: list[float]
    step_hours: float
    floor: float
    ceiling: float
    best: float
    soc: float
    """The plan's own pin: the highest SOC within :data:`PIN_TOLERANCE` of best."""
    price_scale: float
    """The window's typical import price; turns the kWh tolerances into currency."""
    lowest: float
    """The pin is never set under this: the reserve, or the highest SOC the
    battery can reach by the pin when the reserve is out of reach."""

    capacity_wh: float

    def tolerance(self, kwh: float) -> float:
        """A tolerance in kWh per reference battery, as money at this window's prices."""
        return _tolerance(kwh, self.capacity_wh, self.price_scale)

    @property
    def hours(self) -> float:
        return len(self.slots) * self.step_hours

    def cost_at(self, soc: float) -> float:
        return _value_at(self.soc_grid, self.total, soc)

    def reason(self, soc: float) -> str:
        return _plan_reason(
            hours=self.hours,
            pin_hours=self.pin * self.step_hours,
            soc=soc,
            best=self.best,
            at_reserve=self.cost_at(self.floor),
            at_full=self.cost_at(self.ceiling),
            flat=self.tolerance(PIN_TOLERANCE),
        )

    def details(self) -> dict[str, Any]:
        return {
            "solver": "dynamic program",
            # Two spans, both worth stating: the plan runs over `window_hours`, and
            # the SOC it reports is the one it holds at `horizon_hours`. Every cost
            # below is for the whole window, not for the horizon.
            "window_hours": round(self.hours, 1),
            "horizon_hours": round(self.pin * self.step_hours, 1),
            "levels": len(self.soc_grid),
            "plan_cost": round(self.best, 2),
            "cost_at_reserve": round(self.cost_at(self.floor), 2),
            "cost_at_full": round(self.cost_at(self.ceiling), 2),
            "residual_value": round(self.residual, 4),
            "guessed_slots": sum(1 for slot in self.slots if slot.proxied),
            **({"reserve_unreachable": True} if self.lowest < self.floor - 1e-9 else {}),
            **self.notes,
        }


def _shadow_solution(tail: _Tail) -> _ShadowSolution | None:
    """Solve the window once per tail; ``None`` when there is no room to plan in."""
    if "shadow" not in tail.memo:
        tail.memo["shadow"] = _solve_shadow(tail)
    return tail.memo["shadow"]


def _solve_shadow(tail: _Tail) -> _ShadowSolution | None:
    battery = tail.battery
    floor = max(battery.soc_min, tail.reserve)
    ceiling = battery.soc_max
    if battery.capacity_wh <= 0 or ceiling - floor < 1e-6 or not tail.samples:
        return None

    slots, pin, notes = _plan_window(tail)
    residual = _residual_value(tail, slots)
    price_scale = _price_scale(slots)
    soc_grid, total, to_reach = _solve_window(
        tail, slots, pin=pin, floor=floor, ceiling=ceiling, residual=residual
    )

    best = min(total)
    tolerance = _tolerance(PIN_TOLERANCE, battery.capacity_wh, price_scale)
    choice = max(index for index, value in enumerate(total) if value <= best + tolerance)
    # A battery that starts under its reserve with nothing to charge from
    # cannot be told to end on it: hold the most it can actually get to.
    reachable = max(soc for soc, cost in zip(soc_grid, to_reach, strict=True) if cost < inf)
    return _ShadowSolution(
        slots=slots,
        pin=pin,
        notes=notes,
        residual=residual,
        soc_grid=soc_grid,
        total=total,
        step_hours=tail.step_hours,
        floor=floor,
        ceiling=ceiling,
        best=best,
        soc=tail.clamp(max(soc_grid[choice], min(floor, reachable))),
        price_scale=price_scale,
        lowest=min(floor, reachable),
        capacity_wh=battery.capacity_wh,
    )


def _no_room(tail: _Tail) -> EndSocDecision:
    soc = tail.clamp(max(tail.battery.soc_min, tail.reserve))
    return EndSocDecision(
        soc=round(soc, 4),
        reason=f"No room to plan in: holding {soc:.0%}.",
        details={"solver": "degenerate"},
    )


def _shadow_centred(tail: _Tail) -> EndSocDecision:
    """Test 8: the shadow plan, but the middle of the flat rather than its top.

    Test 7 takes the *highest* pin within :data:`PIN_TOLERANCE` of the optimum,
    on the argument that arriving heavy costs a spread while arriving short
    costs a night. The backtest says the argument overpays: the perfect-foresight
    pin sat below Test 7's on 67% of decisions and above it on 24%, by 0.15 SOC
    on average (0.30 at the noon run). Tie-breaking upwards is a bias, and where
    the cost curve is flat it is a bias the solver has no evidence for.

    This rule takes the median pin of everything within :data:`CENTRE_TOLERANCE`
    of the optimum instead, then :data:`CENTRE_SHIFT` below it (never under the
    reserve). A wider band than Test 7's is what the sun-forecast
    noise justifies: two pins that differ by less than the error in the prices
    they were planned from are one answer. Mean regret over 685 days fell from
    0.93 to 0.77 SEK, p99 from 7.7 to 5.8 and the worst case from 26 to 13, and
    every season improved; the shift takes it to about 0.72.

    An earlier form of this test held the physical night cover whenever the plan
    was nearly indifferent to it ("self-use on a draw"). That raised the pin in
    a quarter of decisions and lost money in three of every four of them, more
    the larger the allowance -- 1.07 SEK mean against Test 7's 0.93 -- and it
    still lost when layered on this centred pin, so the draw is gone.
    """
    solution = _shadow_solution(tail)
    if solution is None:
        return _no_room(tail)

    tolerance = solution.tolerance(CENTRE_TOLERANCE)
    band = [
        index for index, value in enumerate(solution.total) if value <= solution.best + tolerance
    ]
    soc = tail.clamp(max(solution.soc_grid[band[len(band) // 2]] - CENTRE_SHIFT, solution.lowest))

    details = solution.details()
    details.update(
        band_low=round(solution.soc_grid[band[0]], 4),
        band_high=round(solution.soc_grid[band[-1]], 4),
    )
    return EndSocDecision(soc=round(soc, 4), reason=solution.reason(soc), details=details)


CANDIDATES: tuple[_Candidate, ...] = (
    _Candidate(TEST_PRICED_COVER, "Test 6 -- priced cover, merit order", _priced_cover),
    _Candidate(TEST_SHADOW_PLAN, "Test 7 -- shadow plan over the visible window", _shadow_plan),
    _Candidate(TEST_CENTRED, "Test 8 -- shadow plan, centred pin", _shadow_centred),
)

ACTIVE_CANDIDATE: str = TEST_CENTRED


# --- the merit order -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _HorizonSlot:
    """One in-horizon timestep, read back out of the tail's proxy lag."""

    when: datetime
    price: float | None
    """The published buy price, or ``None`` where the market had not opened."""
    load_w: float


@dataclass(frozen=True, slots=True)
class _Rung:
    """One step of a merit order: this many battery Wh at this price per kWh."""

    price: float
    energy_wh: float


def _horizon_view(tail: _Tail) -> list[_HorizonSlot]:
    """The horizon's published buy curve and load, recovered from the tail.

    :class:`_Tail` keeps no buy series and no load series -- only the samples
    past the pin -- but each of those was filled from ``when - DAY`` whenever
    the real thing ran out, which for a 24 h horizon is a horizon instant (for a
    longer one it is a later instant, still inside the horizon).
    Load always falls back that way (the borrowed forecast is one horizon
    long); price only where the auction has not cleared, which is why an
    unpublished horizon hour comes back as ``None`` rather than as a guess.
    """
    slots: list[_HorizonSlot] = []
    for sample in tail.samples:
        when = sample.when - DAY
        if when < tail.now or when >= tail.horizon_end:
            continue
        slots.append(
            _HorizonSlot(when, sample.price if sample.price_proxied else None, sample.load_w)
        )
    return slots


def _demand_ladder(tail: _Tail, *, stop: datetime | None) -> list[_Rung]:
    """What a kWh carried past the pin is worth, dearest hour first.

    Two ceilings, and the second is what makes the ladder safe to run on a
    proxied curve. A carried kWh saves the import it displaces -- but only
    while the tail could not have supplied itself more cheaply, and the tail
    can always buy at the lowest price it has already seen. Past that trough
    the value of carrying collapses to the cost of the trough itself, however
    dear the hour looks.
    """
    battery = tail.battery
    charge = battery.charge_efficiency or 1.0
    discharge = battery.discharge_efficiency or 1.0

    rungs: list[_Rung] = []
    cheapest_so_far = float("inf")
    for sample in tail.samples:
        if stop is not None and sample.when >= stop:
            break
        if sample.price is None:
            continue
        cheapest_so_far = min(cheapest_so_far, sample.price)
        pv_w = 0.0 if sample.pv_proxied else sample.pv_w
        deficit_wh = max(0.0, sample.load_w - pv_w) * tail.step_hours
        if deficit_wh <= 0:
            continue
        displaced = discharge * (sample.price - battery.weight_battery_discharge)
        refill_in_tail = (cheapest_so_far + battery.weight_battery_charge) / charge
        rungs.append(_Rung(min(displaced, refill_in_tail), deficit_wh / discharge))
    rungs.sort(key=lambda rung: rung.price, reverse=True)
    return rungs


def _supply_ladder(tail: _Tail, horizon: list[_HorizonSlot]) -> list[_Rung]:
    """Every way of having a kWh in the battery at the pin, cheapest first.

    A purchase in a published horizon hour is rationed by what the charger and
    what is left of the connection could take in that slot: a target nobody can
    reach is not free, because the solver spends the whole horizon chasing it.
    Energy already above the reserve is not free either -- keeping it forgoes
    the best thing it could have done before the pin, which on this tariff is
    usually displacing the horizon's own evening rather than selling into it.
    """
    battery = tail.battery
    charge = battery.charge_efficiency or 1.0
    discharge = battery.discharge_efficiency or 1.0

    rungs = [
        _Rung(
            (slot.price + battery.weight_battery_charge) / charge,
            min(
                battery.charge_power_at_soc(tail.soc_init),
                max(0.0, tail.grid.import_max_w - slot.load_w),
            )
            * tail.step_hours
            * charge,
        )
        for slot in horizon
        if slot.price is not None
    ]
    held_wh = max(0.0, (tail.soc_init - tail.reserve) * battery.capacity_wh)
    best = _best_horizon_use(tail, horizon)
    if held_wh > 0 and best is not None:
        rungs.append(_Rung(discharge * (best - battery.weight_battery_discharge), held_wh))
    rungs = [rung for rung in rungs if rung.energy_wh > 0]
    rungs.sort(key=lambda rung: rung.price)
    return rungs


def _best_horizon_use(tail: _Tail, horizon: list[_HorizonSlot]) -> float | None:
    """The most a kWh already in the battery could earn before the pin.

    Kept on both sides of the meter on purpose: exporting earns the sell curve,
    self-consumption saves the buy curve, and on a ``1.25x spot + 0.80`` import
    the second is worth far more almost everywhere. Taking the larger is what
    stops the rule carrying energy past a horizon peak that wanted it more than
    the tail does.
    """
    prices = [slot.price for slot in horizon if slot.price is not None]
    best_sell = max(
        (point.value for point in tail.sell if tail.now <= point.time < tail.horizon_end),
        default=None,
    )
    options = [value for value in (max(prices) if prices else None, best_sell) if value is not None]
    return max(options) if options else None


def _clear_ladders(
    demand: list[_Rung], supply: list[_Rung], ceiling_wh: float
) -> tuple[float, float]:
    """Match the ladders; return the energy carried and what the last kWh cost.

    Demand falls and supply rises, so the first rung where value stops covering
    cost is the last one worth taking -- no need to look further down either
    ladder.
    """
    carried = 0.0
    marginal = 0.0
    index = 0
    left = supply[0].energy_wh if supply else 0.0
    for rung in demand:
        need = rung.energy_wh
        while need > 0 and index < len(supply) and carried < ceiling_wh:
            if supply[index].price > rung.price + 1e-9:
                return carried, marginal
            take = min(need, left, ceiling_wh - carried)
            carried += take
            need -= take
            left -= take
            marginal = supply[index].price
            if left <= 1e-9:
                index += 1
                left = supply[index].energy_wh if index < len(supply) else 0.0
        if index >= len(supply) or carried >= ceiling_wh:
            break
    return carried, marginal


# --- the shadow plan -----------------------------------------------------------


@dataclass(slots=True)
class _PlanSlot:
    """One timestep of the window the shadow plan is solved over."""

    when: datetime
    net_w: float
    """Load minus PV at the meter, before the battery does anything."""
    buy: float
    sell: float
    proxied: bool
    """True when the buy price is yesterday's curve rather than a cleared market."""
    pv_w: float = 0.0
    """PV alone, for ``no_charge_from_grid``: EMHASS caps battery charge at it."""
    sell_proxied: bool = False
    """True when the sell price is yesterday's curve rather than a cleared market."""


def _plan_window(tail: _Tail) -> tuple[list[_PlanSlot], int, dict[str, Any]]:
    """Every timestep from now to the far end of the tail, and where the pin sits.

    The tail half is read straight off ``tail.samples``. The horizon half has to
    be reconstructed, because :class:`_Tail` was built for backward-walking
    rules and carries the world inside the horizon only in pieces:

    *Load* is exact, by accident of how the series are shaped. The companion's
    load series is one horizon long, so ``_build_tail`` filled every tail sample
    from ``load(when - DAY)``: the tail's load profile *is* the horizon's,
    shifted forward a day, and reading it back gives the in-horizon load to the
    watt. Where a longer forecast makes the tail genuine, the same read is the
    ordinary daily-profile assumption the tail would have used anyway.

    *Prices* are read from each supplied series directly. Only where the buy
    series does not cover a slot is it recovered: both curves come off the
    same spot price through an affine tariff, so :func:`_buy_from_sell` fits
    one against the other. Where the fit does not hold, or a side is missing,
    the slot is marked guessed and falls under :func:`_flatten_guesses`.

    *PV* is read straight from ``tail.pv``, which is carried whole.
    """
    step = tail.step
    horizon = tail.horizon_end - tail.now
    pin = max(0, round(horizon / step))
    # Where the in-horizon step at index i finds its twin in the tail: the
    # sample one day later. Zero for a 24 h horizon; negative for a longer
    # one, where it is clamped, so the twin is exact only for the slots in the
    # last 24 h of the horizon (earlier slots reuse the first tail sample).
    shift = round((DAY - horizon) / step)
    samples = tail.samples
    slope, intercept, trusted = _buy_from_sell(samples)
    fallback_buy = _mean([sample.price for sample in samples if sample.price is not None])
    guessed_pv = False
    used_fit = False

    slots: list[_PlanSlot] = []
    for index in range(pin):
        when = tail.now + index * step
        twin = samples[min(max(index + shift, 0), len(samples) - 1)]

        pv_w = _real_value(tail.pv, when)
        if pv_w is None:
            previous = _real_value(tail.pv, when - DAY)
            # Inside the horizon the discounted proxy is the pin-*raising*
            # reading of a guessed sun and zero is not, which is the same
            # one-sidedness the tail applies with the sign flipped: there, sun
            # shortens what must be carried, so guessed sun counts as darkness.
            pv_w = 0.0 if previous is None else previous * PV_PROXY_CONFIDENCE
            guessed_pv = guessed_pv or pv_w > 0

        sell = _real_value(tail.sell, when)
        buy = _real_value(tail.buy, when)
        buy_proxied = False
        sell_proxied = False
        if sell is None:
            sell = _real_value(tail.sell, when - DAY)
            # No export series at all is a known zero, not a guess, so a
            # supplied buy curve keeps its shape.
            sell_proxied = bool(tail.sell)
        if buy is None:
            if trusted and sell is not None and not sell_proxied:
                buy = slope * sell + intercept
            else:
                buy = twin.price if twin.price is not None else fallback_buy
                buy_proxied = True
            used_fit = True
        if sell is None:
            sell = twin.sell if twin.sell is not None else 0.0
            sell_proxied = sell_proxied or bool(tail.sell)
        slots.append(
            _PlanSlot(when, twin.load_w - pv_w, buy, sell, buy_proxied, pv_w, sell_proxied)
        )

    for sample in samples:
        pv_w = 0.0 if sample.pv_proxied else sample.pv_w
        buy = sample.price if sample.price is not None else fallback_buy
        slots.append(
            _PlanSlot(
                sample.when,
                sample.load_w - pv_w,
                buy,
                sample.sell if sample.sell is not None else 0.0,
                sample.price_proxied or sample.price is None,
                pv_w,
                sample.sell_proxied or (bool(tail.sell) and sample.sell is None),
            )
        )

    notes: dict[str, Any] = {
        "price_model": (
            PRICE_MODEL_SUPPLIED
            if not used_fit
            else PRICE_MODEL_TARIFF
            if trusted
            else PRICE_MODEL_UNTRUSTED
        ),
    }
    if guessed_pv:
        notes["horizon_pv_guessed"] = True
    notes.update(_flatten_guesses(slots))
    return slots, pin, notes


def _buy_from_sell(samples: list[_Sample]) -> tuple[float, float, bool]:
    """Least-squares ``buy = a x sell + b`` over the tail's own price pairs.

    :class:`_Tail` carries the sell series whole and the buy series not at all,
    but both are the same spot curve through an affine tariff, and the tail
    samples hold one matched pair per timestep. Two distinct prices are enough
    to recover the tariff; the fit is over all of them so that a single rounded
    value cannot set it. The residual check decides whether the result may be
    treated as data or only as a guess.
    """
    pairs = [
        (sample.sell, sample.price)
        for sample in samples
        if sample.sell is not None and sample.price is not None
    ]
    if len(pairs) < 2:
        return 0.0, 0.0, False
    mean_sell = sum(sell for sell, _ in pairs) / len(pairs)
    mean_buy = sum(buy for _, buy in pairs) / len(pairs)
    variance = sum((sell - mean_sell) ** 2 for sell, _ in pairs)
    if variance <= 1e-12:
        return 0.0, mean_buy, False
    slope = sum((sell - mean_sell) * (buy - mean_buy) for sell, buy in pairs) / variance
    intercept = mean_buy - slope * mean_sell
    worst = max(abs(slope * sell + intercept - buy) for sell, buy in pairs)
    return slope, intercept, worst <= FIT_TOLERANCE * max(abs(mean_buy), 1e-6)


def _flatten_guesses(slots: list[_PlanSlot]) -> dict[str, Any]:
    """Strip the shape out of every guessed price, and keep only its level.

    The one place this design could quietly ruin itself. A rule can decline to
    act on a proxied input; a solver has no such gesture -- it believes its
    inputs absolutely, and handed yesterday's curve it will trade yesterday's
    troughs against today's peaks as confidently as if the auction had cleared.
    That is precisely the calculation :func:`_sale_credit` refuses to make.

    So a guessed price keeps its *level* and loses its *shape*: every guessed
    slot becomes the median of the guessed slots, which leaves the solver
    knowing that energy past the close will be needed and will cost roughly
    what it costs today, and leaves it nothing to trade against. Floored (buys)
    and capped (sells) at the published median, so a guess can never make the
    future look cheaper to buy or richer to sell than the market that has
    actually cleared.
    """
    notes: dict[str, Any] = {}
    guessed_buy = [slot for slot in slots if slot.proxied]
    if guessed_buy:
        published_buy = [slot.buy for slot in slots if not slot.proxied]
        buy = _median([slot.buy for slot in guessed_buy])
        if published_buy:
            buy = max(buy, _median(published_buy))
        for slot in guessed_buy:
            slot.buy = buy
        notes["guessed_buy"] = round(buy, 4)

    guessed_sell = [slot for slot in slots if slot.sell_proxied]
    if guessed_sell:
        published_sell = [slot.sell for slot in slots if not slot.sell_proxied]
        sell = _median([slot.sell for slot in guessed_sell])
        if published_sell:
            sell = min(sell, _median(published_sell))
        for slot in guessed_sell:
            slot.sell = sell
        notes["guessed_sell"] = round(sell, 4)

    return notes


def _price_level(slots: list[_PlanSlot]) -> float:
    """The window's typical import price: median, floored at the published median."""
    published = [slot.buy for slot in slots if not slot.proxied]
    level = _median([slot.buy for slot in slots])
    if published:
        level = max(level, _median(published))
    return level


def _price_scale(slots: list[_PlanSlot]) -> float:
    """The price that turns a kWh tolerance into money for this window.

    The typical import price, but never less than the typical *size* of a
    price: spot-only tariffs on a windy weekend have a median near zero while
    still swinging either way, and a band scaled by ~0 would collapse every
    centring rule onto the bare optimum.
    """
    return max(abs(_price_level(slots)), _median([abs(slot.buy) for slot in slots]))


def _tolerance(kwh: float, capacity_wh: float, price_scale: float) -> float:
    """``kwh`` per reference battery, scaled to this battery and priced at ``price_scale``."""
    return kwh * capacity_wh / TOLERANCE_REFERENCE_WH * price_scale


def _residual_value(tail: _Tail, slots: list[_PlanSlot]) -> float:
    """What a kWh above the reserve is worth at the far end of the tail.

    Moving the end of the window out a day does not remove the need for a terminal value,
    it relocates it; without one the program simply empties the battery into the
    last half hour. The import it would displace, at the window's median price,
    is the only valuation of stored energy that needs no assumption beyond "it
    will be used" -- a median over ~96 slots cannot be moved by one bad guess,
    and it now sits a whole day of dispatch away from the pin. Floored at the
    published median under the same rule as everything else.
    """
    return _price_level(slots) * (tail.battery.discharge_efficiency or 1.0)


def _solve_window(
    tail: _Tail,
    slots: list[_PlanSlot],
    *,
    pin: int,
    floor: float,
    ceiling: float,
    residual: float,
) -> tuple[list[float], list[float], list[float]]:
    """``cost_to_reach + cost_to_go`` at every SOC on the grid, at the pin.

    Returns the grid, the totals and ``cost_to_reach`` alone, whose infinite
    entries are the pins the battery cannot get to at all.

    The grid runs from ``floor`` (the reserve) to ``ceiling``, extended down to
    ``soc_init`` when the battery starts under its reserve: it starts with the
    energy it has, not the energy it should have. Below the reserve it may hold
    or charge but never discharge.

    ``no_charge_from_grid`` caps the charge at PV, as EMHASS does; a jump is
    allowed when it is within half a level of the PV, the nearest the coarse
    grid can come. ``no_discharge_to_grid`` stops battery energy earning at
    the export price: export beyond the PV surplus is still possible on the
    grid (a jump is coarser than a small load) but is worth nothing, so the
    plan learns to spread a discharge over the load rather than sell it.

    Losses fall on whichever side of the meter the energy crosses, wear is
    charged per kWh of throughput, and export is capped at the connection and
    earns nothing at a price of zero or below.

    The connection limit is applied to the *increment* the battery adds over
    what the house would have imported idle, and applied hard. The plan does
    not choose the load: an hour whose load alone exceeds the limit is not one
    the battery may be charged for, only one it may not make worse. Nothing can
    go infeasible, because the do-nothing jump has zero increment by
    construction, so every SOC always keeps one affordable move.

    The transition cost depends only on how far the SOC moves, never on where
    it started, so one kernel of ``2 x span + 1`` jump costs per timestep drives
    a min-plus sweep over the whole grid -- which is what keeps a 96-step
    program inside a tenth of a second without numpy.
    """
    battery = tail.battery
    capacity = battery.capacity_wh
    charge_efficiency = battery.charge_efficiency or 1.0
    discharge_efficiency = battery.discharge_efficiency or 1.0
    step_hours = tail.step_hours

    bottom = max(0.0, min(floor, tail.soc_init))
    reach = (
        max(
            battery.charge_power_max_w * charge_efficiency,
            battery.discharge_power_max_w / discharge_efficiency,
        )
        * step_hours
    )
    levels = SOC_LEVELS
    # The slower direction sets the resolution, or it would stay blocked.
    slowest = min(
        (
            energy
            for energy in (
                battery.charge_power_max_w * charge_efficiency * step_hours,
                battery.discharge_power_max_w / discharge_efficiency * step_hours,
            )
            if energy > 0
        ),
        default=0.0,
    )
    if slowest > 0:
        needed = ceil((ceiling - bottom) * capacity / slowest) + 1
        levels = max(SOC_LEVELS, min(MAX_SOC_LEVELS, needed))
    soc_grid = [bottom + (ceiling - bottom) * index / (levels - 1) for index in range(levels)]
    level_wh = (ceiling - bottom) / (levels - 1) * capacity
    # First level at or above the reserve; nothing discharges to a level below it.
    reserve_index = next(index for index, soc in enumerate(soc_grid) if soc >= floor - 1e-9)

    span = min(levels - 1, max(1, ceil(reach / level_wh)))

    power: list[float] = []
    wear: list[float] = []
    blocked: list[bool] = []
    for jump in range(-span, span + 1):
        delta_wh = jump * level_wh
        charge_w = delta_wh / (charge_efficiency * step_hours) if delta_wh > 0 else 0.0
        discharge_w = -delta_wh * discharge_efficiency / step_hours if delta_wh < 0 else 0.0
        power.append(charge_w - discharge_w)
        wear.append(
            (
                charge_w * battery.weight_battery_charge
                + discharge_w * battery.weight_battery_discharge
            )
            * step_hours
            / 1000
        )
        blocked.append(
            charge_w > battery.charge_power_max_w + 1e-6
            or discharge_w > battery.discharge_power_max_w + 1e-6
        )

    import_max = tail.grid.import_max_w
    export_max = tail.grid.export_max_w
    no_charge = battery.no_charge_from_grid
    no_discharge = battery.no_discharge_to_grid
    # Exporting is priced by its sign, as EMHASS prices it, unless curtailment
    # is on: then surplus can be shed for free and a negative price is never
    # paid. Approximation: export above ``export_max`` is still dropped
    # unpriced, and curtailment is read from the grid setting, not the
    # resolved payload (profiles can override it).
    curtailable = bool(tail.grid.compute_curtailment)
    # Half a level of AC charge: the slack that rounds PV to the nearest jump.
    charge_slack_w = level_wh / (2 * charge_efficiency * step_hours)

    def kernel(slot: _PlanSlot) -> list[tuple[int, float]]:
        """Finite (jump offset, cost) pairs for one timestep."""
        ceiling_w = max(import_max, slot.net_w)
        surplus_w = max(0.0, -slot.net_w)
        moves: list[tuple[int, float]] = []
        for index, p_ac in enumerate(power):
            if blocked[index]:
                continue
            if no_charge and p_ac > max(0.0, slot.pv_w) + charge_slack_w + 1e-6:
                continue
            grid_w = slot.net_w + p_ac
            if grid_w > ceiling_w + 1e-6:
                continue
            imported = grid_w if grid_w > 0.0 else 0.0
            exported = min(-grid_w, export_max) if grid_w < 0.0 else 0.0
            if no_discharge and p_ac < 0.0:
                exported = min(exported, surplus_w)
            export_price = max(slot.sell, 0.0) if curtailable else slot.sell
            cost = imported * slot.buy - exported * export_price
            moves.append((index, cost * step_hours / 1000 + wear[index]))
        return moves

    def sweep(value: list[float], moves: list[tuple[int, float]], *, forward: bool) -> list[float]:
        """``out[i] = min over jumps of cost(jump) + value[i + jump]``.

        A jump that discharges into a level under the reserve is skipped.
        """
        out = [inf] * levels
        for level in range(levels):
            best = inf
            base = level - span
            for offset, cost in moves:
                target = base + offset
                if 0 <= target < levels:
                    # Forward, the jump runs target -> level; backward, level -> target.
                    landing, source = (level, target) if forward else (target, level)
                    if landing < reserve_index and landing < source:
                        continue
                    candidate = cost + value[target]
                    if candidate < best:
                        best = candidate
            out[level] = best
        return out

    to_go = [-(soc - floor) * capacity / 1000 * residual for soc in soc_grid]
    for index in range(len(slots) - 1, pin - 1, -1):
        to_go = sweep(to_go, kernel(slots[index]), forward=False)

    start = min(
        range(levels),
        key=lambda index: abs(soc_grid[index] - min(max(tail.soc_init, bottom), ceiling)),
    )
    to_reach = [inf] * levels
    to_reach[start] = 0.0
    for index in range(pin):
        # Arriving is the same walk read backwards: where the value pass asks
        # what a jump leads to, this asks what it came from.
        moves = [(2 * span - offset, cost) for offset, cost in kernel(slots[index])]
        to_reach = sweep(to_reach, moves, forward=True)

    total = [reach_cost + go_cost for reach_cost, go_cost in zip(to_reach, to_go, strict=True)]
    return soc_grid, total, to_reach


# --- the shared view ---------------------------------------------------------


def _build_tail(
    *,
    soc_init: float,
    battery: BatteryConfig,
    now: datetime,
    horizon_end: datetime,
    step: timedelta,
    pv: Series,
    load: Series,
    buy_price: Series,
    sell_price: Series,
    grid: GridConfig,
    load_source: str,
    price_real_end: datetime | None = None,
) -> _Tail:
    """Walk the lookahead window once, filling every gap with a flagged guess."""
    day = timedelta(hours=24)
    step_hours = step.total_seconds() / 3600
    load_mean = sum(load.values) / len(load)
    samples: list[_Sample] = []
    price_proxied = pv_proxied = pv_unknown = price_forecast = False

    when = horizon_end
    while when < horizon_end + LOOKAHEAD:
        pv_w = _real_value(pv, when)
        sample_proxied = False
        if pv_w is None:
            # Where the forecast ends, the previous day's shape is the only
            # evidence there is. Discounted hard, and barred from the bridge
            # (see _Tail.deficit_until), because unlike prices the daily
            # *shape* of PV is weather, not structure.
            previous_day = _real_value(pv, when - day)
            if previous_day is None:
                pv_w = 0.0
                pv_unknown = True
            else:
                pv_w = previous_day * PV_PROXY_CONFIDENCE
                sample_proxied = pv_w > 0
                pv_proxied = pv_proxied or sample_proxied

        load_w = _real_value(load, when)
        if load_w is None:
            # The load profile is a daily pattern, so yesterday's same slot is
            # the honest statistical guess; the mean is the last resort.
            load_w = _real_value(load, when - day)
            if load_w is None:
                load_w = load_mean

        price = _real_value(buy_price, when)
        sample_price_proxied = False
        if price is not None and price_real_end is not None and when > price_real_end:
            price_forecast = True
        if price is None:
            # Prices repeat their daily *shape* (night trough, evening peak),
            # so before tomorrow's market publishes, today's curve shifted a
            # day is a usable proxy -- flagged, so nobody mistakes it for data.
            price = _real_value(buy_price, when - day)
            if price is not None:
                sample_price_proxied = True
                price_proxied = True

        sell = _real_value(sell_price, when)
        sample_sell_proxied = False
        if sell is None:
            sell = _real_value(sell_price, when - day)
            sample_sell_proxied = bool(sell_price)

        samples.append(
            _Sample(
                when,
                pv_w,
                sample_proxied,
                load_w,
                price,
                sample_price_proxied,
                sell,
                sample_sell_proxied,
            )
        )
        when += step

    return _Tail(
        battery=battery,
        grid=grid,
        soc_init=soc_init,
        now=now,
        horizon_end=horizon_end,
        step=step,
        samples=samples,
        blocks=_surplus_blocks(samples, step_hours),
        cheap_threshold=_percentile(buy_price.values, CHEAP_PERCENTILE),
        material_wh=SURPLUS_MATERIAL_FRACTION * battery.capacity_wh,
        pv=pv,
        sell=sell_price,
        buy=buy_price,
        price_proxied=price_proxied,
        price_forecast=price_forecast,
        pv_proxied=pv_proxied,
        pv_unknown=pv_unknown,
        load_source=load_source,
    )


def _price_tail(tail: _Tail) -> str:
    """Where the tail's prices came from; a yesterday guess outranks a forecast."""
    if tail.price_proxied:
        return PRICE_TAIL_PROXY
    return PRICE_TAIL_FORECAST if tail.price_forecast else PRICE_TAIL_KNOWN


@dataclass(slots=True)
class _Cover:
    """What the battery must hold at the pin to stay off its reserve."""

    soc: float
    energy_wh: float
    """``soc`` above the reserve, in battery Wh -- what could be sold at all."""
    binding_at: datetime | None
    """When the battery would touch the reserve. ``None`` means it never does."""
    raw_soc: float = 0.0
    """The requirement before the battery's own size was applied. Above
    ``soc_max`` it says the night is longer than the battery, which is a fact
    worth reporting rather than a number to round away."""


@dataclass(slots=True)
class _Sale:
    """A profitable round trip: sell before the pin, buy back before sunrise."""

    energy_wh: float = 0.0
    margin: float = 0.0
    sell_price: float = 0.0
    buy_price: float = 0.0
    blocked: str = ""
    """Why nothing was sold, when nothing was. Empty when a sale was made."""


def _required_soc(
    tail: _Tail,
    *,
    refills: set[datetime] | None = None,
    reset_from: datetime | None = None,
) -> _Cover:
    """The lowest SOC at the pin that never puts the battery under its reserve.

    A backward pass, which is what makes it a single rule rather than a set of
    cases. Walking from the far end of the lookahead towards the pin,
    ``required`` is the minimum SOC at each step for the remainder to survive:
    a deficit raises it by what the battery must supply, a surplus lowers it by
    what the sun will put back, and the floor at the reserve is what makes sun
    beyond the battery's capacity stop counting -- 40 kWh of Sunday cannot
    excuse arriving empty on Saturday evening, it just resets the requirement
    to the reserve and no further.

    The ceiling at ``soc_max`` matters for the same reason in the other
    direction: a requirement above full is unreachable, and carrying it
    backwards through a later surplus would understate what that surplus can
    really pay for.

    Proxied PV counts as darkness, as it does in :meth:`_Tail.deficit_until`:
    guessed sun may never shorten what the house has to carry.

    Two ways to say the requirement stops. ``reset_from`` is an instant past
    which the battery is somebody else's problem; ``refills`` is a set of
    individual timestamps that reset it. Both exist because "the sun comes
    back" is not the only way a night can end -- see :func:`_cover_horizon` for
    the one case where a grid purchase is accepted as the end of one.
    """
    battery = tail.battery
    capacity = battery.capacity_wh
    charge_efficiency = battery.charge_efficiency or 1.0
    discharge_efficiency = battery.discharge_efficiency or 1.0
    required = raw = tail.reserve
    binding: datetime | None = None

    for sample in reversed(tail.samples):
        covered = (reset_from is not None and sample.when >= reset_from) or (
            refills is not None and sample.when in refills
        )
        if covered:
            required = raw = tail.reserve
            binding = None
            continue
        pv_w = 0.0 if sample.pv_proxied else sample.pv_w
        net_wh = (sample.load_w - pv_w) * tail.step_hours
        # Losses fall on whichever side of the meter the energy crosses: a
        # deficit costs more out of the battery than it delivers, a surplus
        # banks less than it offers.
        delta_wh = net_wh / discharge_efficiency if net_wh >= 0 else net_wh * charge_efficiency
        raised = required + delta_wh / capacity
        if raised <= tail.reserve:
            required = raw = tail.reserve
            binding = None
        else:
            if required <= tail.reserve:
                # Coming out of a covered stretch: this is where the drawdown
                # that sets the requirement ends, i.e. the moment the battery
                # would run down to its reserve.
                binding = sample.when + tail.step
            required = min(battery.soc_max, raised)
            raw = max(tail.reserve, raw + delta_wh / capacity)

    return _Cover(
        soc=required,
        energy_wh=max(0.0, (required - tail.reserve) * capacity),
        binding_at=binding,
        raw_soc=raw,
    )


def _cover_horizon(tail: _Tail) -> tuple[datetime | None, str]:
    """Where the cover's responsibility ends, and what ends it.

    The *last* forecast surplus block, not the first. Stopping at the first
    would ignore a weak day that cannot pay for the night behind it -- exactly
    the case a pin landing mid-morning has to get right -- while running to the
    edge of the lookahead would demand cover for the darkness after the final
    sunrise, which is a property of the window rather than of the world.

    Only forecast blocks qualify. A block inferred from the previous day may
    lengthen what has to be carried but never shorten it, the same asymmetry
    :func:`_replenishment` applies.

    With no forecast sun at all, a cheap hour ends the night instead: a week of
    December overcast has no sun to wait for, and refusing the grid there would
    pin every run at ``soc_max``.
    """
    block = tail.last_block(proxied=False)
    if block is not None:
        return block.start, REPLENISH_SOLAR
    cheap_at = tail.first_cheap()
    if cheap_at is not None:
        return cheap_at, REPLENISH_CHEAP_GRID
    return None, REPLENISH_NONE


def _sale_credit(tail: _Tail, binding_at: datetime | None, carry_wh: float) -> _Sale:
    """How much of the cover is worth selling before the pin instead of carrying.

    The trade is explicit: release a kWh into a high-priced hour before the
    pin, buy it back at the cheapest hour before the battery would have hit its
    reserve. It pays when

        ``sell x discharge_eff  >  buy / charge_eff + wear``

    with wear the configured charge and discharge cycle costs. Both prices are
    the tariff's own -- on a ``1.25x spot + adder`` import this is a high bar,
    which is the honest answer rather than a conservative one.

    Only *published* buy prices qualify. Tomorrow night's curve is a proxy for
    half the evening on most runs, and a spread computed against a guess is
    exactly the calculation that talks a battery into arriving empty. Refusing
    it fails towards carrying the energy, which is the recoverable mistake.

    The credit is an energy, not a verdict: it is capped by what could
    physically leave in the profitable hours, and by the cover itself, so a
    single expensive slot releases one slot's worth rather than the night.
    """
    if carry_wh <= 0 or binding_at is None:
        return _Sale()
    if not tail.sell:
        return _Sale(blocked=SALE_NO_SELL_PRICE)

    published = [
        sample.price
        for sample in tail.samples
        if sample.when < binding_at and sample.price is not None and not sample.price_proxied
    ]
    if not published:
        return _Sale(blocked=SALE_PRICES_UNPUBLISHED)
    buy = min(published)

    battery = tail.battery
    wear = battery.weight_battery_discharge + battery.weight_battery_charge
    restore = buy / (battery.charge_efficiency or 1.0) + wear
    # Selling is limited by whichever gives way first, the battery or the
    # meter; on a hybrid inverter both are usually the same number.
    power_w = min(tail.grid.export_max_w, battery.discharge_power_max_w)
    slot_hours = (tail.sell.step() or tail.step).total_seconds() / 3600

    sellable_wh = 0.0
    best_margin = 0.0
    best_price = 0.0
    for point in tail.sell:
        if point.time < tail.now or point.time >= tail.horizon_end:
            continue
        margin = point.value * (battery.discharge_efficiency or 1.0) - restore
        if margin <= 0:
            continue
        sellable_wh += power_w * slot_hours
        if margin > best_margin:
            best_margin, best_price = margin, point.value

    if sellable_wh <= 0:
        return _Sale(blocked=SALE_NO_MARGIN, buy_price=buy)
    return _Sale(
        energy_wh=min(sellable_wh, carry_wh),
        margin=best_margin,
        sell_price=best_price,
        buy_price=buy,
    )


def _surplus_blocks(samples: list[_Sample], step_hours: float) -> list[_Block]:
    """Contiguous runs of PV above load, tolerant of short cloudy gaps."""
    gap_limit = SURPLUS_BLOCK_GAP.total_seconds() / 3600
    blocks: list[_Block] = []
    start: datetime | None = None
    energy = 0.0
    proxied = False
    gap = 0.0

    for sample in samples:
        surplus_wh = (sample.pv_w - sample.load_w) * step_hours
        if surplus_wh > 0:
            if start is None:
                start, energy, proxied = sample.when, 0.0, False
            energy += surplus_wh
            proxied = proxied or sample.pv_proxied
            gap = 0.0
        elif start is not None:
            gap += step_hours
            if gap >= gap_limit:
                blocks.append(_Block(start, energy, proxied))
                start = None
    if start is not None:
        blocks.append(_Block(start, energy, proxied))
    return blocks


def _annotate_reach(decision: EndSocDecision, tail: _Tail) -> None:
    """Flag a target the battery cannot physically reach in the time left.

    Annotate, do not clamp: from EMHASS 0.18 an over-ambitious ``soc_final``
    is a soft constraint the solver approaches as closely as power limits
    allow, warning rather than going infeasible. It knows the physics better
    than a bound recomputed here would.
    """
    hours = (tail.horizon_end - tail.now).total_seconds() / 3600
    if hours <= 0:
        return
    battery = tail.battery
    capacity = battery.capacity_wh
    reach_up_hours = battery.hours_to_charge(tail.soc_init, decision.soc)
    reach_down = battery.discharge_power_max_w * hours / capacity
    if reach_up_hours > hours + 1e-6 or decision.soc < tail.soc_init - reach_down - 1e-6:
        decision.details["unreachable"] = True
        return
    if battery.no_charge_from_grid and decision.soc > tail.soc_init + 1e-6:
        # Power is not the limit when only the sun may charge: energy is.
        need_wh = (decision.soc - tail.soc_init) * capacity
        if _horizon_pv_wh(tail) * (battery.charge_efficiency or 1.0) < need_wh - 1e-6:
            decision.details["unreachable"] = True


def _horizon_pv_wh(tail: _Tail) -> float:
    """PV forecast energy between now and the horizon's end; unknown counts as none."""
    total = 0.0
    when = tail.now
    while when < tail.horizon_end:
        total += max(0.0, _real_value(tail.pv, when) or 0.0) * tail.step_hours
        when += tail.step
    return total


# --- explanations ------------------------------------------------------------


def _pv_tail(tail: _Tail) -> str:
    if tail.pv_proxied:
        return PV_TAIL_PROXY
    if tail.pv_unknown:
        return PV_TAIL_ZERO
    return PV_TAIL_KNOWN


def _priced_reason(tail: _Tail, soc: float, carry_wh: float, bound: str) -> str:
    if bound == BOUND_PRICED_LIFT:
        return (
            f"Carrying {carry_wh / 1000:.1f} kWh past the horizon -- more than "
            "the house strictly needs -- because cheap hours before the pin beat "
            f"what the tail would otherwise import: ending at {soc:.0%}."
        )
    if bound == BOUND_RESERVE:
        return f"Nothing past the horizon pays for itself, so ending at the {soc:.0%} reserve."
    return (
        f"Covering {carry_wh / 1000:.1f} kWh on top of the {tail.reserve:.0%} "
        "reserve: no hour before the pin is cheap enough to be worth carrying "
        f"more, so ending at {soc:.0%}."
    )


def _plan_reason(
    *,
    hours: float,
    pin_hours: float,
    soc: float,
    best: float,
    at_reserve: float,
    at_full: float,
    flat: float,
) -> str:
    """One sentence naming all three spans, because they are all different.

    The plan runs over ``hours`` (the horizon plus the lookahead), the number
    it reports is the SOC at ``pin_hours`` (the horizon's end, which is the
    only instant EMHASS can be told about), and the money it quotes is the
    difference in *whole-window* cost between that pin and the worst one. Say
    "at the horizon" alone in a sentence that has just said "48 h" and a reader
    has no way to tell which of the two the percentage belongs to.
    """
    saved = max(at_reserve, at_full) - best
    if saved <= flat:
        return (
            f"Planning {hours:.0f} h ahead, every SOC at the {pin_hours:.0f} h mark "
            f"costs about the same over those {hours:.0f} h; taking {soc:.0%}."
        )
    against = "arriving at the reserve" if at_reserve >= at_full else "arriving full"
    return (
        f"Planning {hours:.0f} h ahead, the cheapest way through holds {soc:.0%} at "
        f"the {pin_hours:.0f} h horizon -- {saved:.2f} cheaper across the whole "
        f"{hours:.0f} h than {against}."
    )


# --- series helpers ----------------------------------------------------------


def _percentile(values: tuple[float, ...], fraction: float) -> float:
    """The value ``fraction`` of the way up the sorted values (no interpolation)."""
    ordered = sorted(values)
    index = int(fraction * (len(ordered) - 1))
    return ordered[max(0, min(len(ordered) - 1, index))]


def _real_value(series: Series, when: datetime) -> float | None:
    """``value_at``, but only within the span the series actually covers.

    ``Series.value_at`` holds its last value forever forward; past the end
    that is exactly the flat-lined-forecast trap this module exists to avoid,
    so coverage is checked first.
    """
    if not series or not series.covers(when):
        return None
    return series.value_at(when)


def _value_at(soc_grid: list[float], total: list[float], soc: float) -> float:
    """The shadow plan's cost at one SOC, over the levels it could actually reach."""
    finite = [(grid, cost) for grid, cost in zip(soc_grid, total, strict=True) if cost < inf]
    if not finite:
        return inf
    if soc <= finite[0][0]:
        return finite[0][1]
    for (low, low_cost), (high, high_cost) in pairwise(finite):
        if soc <= high:
            weight = (soc - low) / (high - low) if high > low else 0.0
            return low_cost + weight * (high_cost - low_cost)
    return finite[-1][1]


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0
