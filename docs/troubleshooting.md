# Troubleshooting

**Before anything else: download diagnostics and attach it.** Settings ->
Devices & services -> EMHASS Companion -> the device page -> the three-dot
menu -> Download diagnostics. It answers most of what a maintainer would
otherwise have to ask for by hand -- whether the add-on is reachable, whether
every entity id the config points at actually exists and holds a sane value,
what EMHASS's own configuration currently is, and the integration's own
recent log lines -- in one file. See [What the bundle
contains](#what-the-bundle-contains) below for exactly what is in it and what
is redacted before you attach it anywhere public.

Running [`inspect_bundle.py`](https://github.com/smefa/emhass-ha-companion/blob/main/scripts/inspect_bundle.py)
against it first is worth doing even before opening an issue -- it is a
standalone, dependency-free script that reads the same download and flags the
patterns that most often turn out to be the actual cause:

```sh
python3 scripts/inspect_bundle.py diagnostics.json
```

It prints a short summary (backend reachability, last run, plan age, how many
referenced entities have a problem) followed by a graded list of findings,
and exits non-zero if it found anything at the CRITICAL level. It cannot run
EMHASS's solver, so "the optimisation problem is infeasible" specifically has
its own script -- see below.

## What the bundle contains

Diagnostics is a JSON file built fresh every time it is downloaded. Besides
the entry's own options and the last optimisation's outputs (plan, payload,
warnings), it now also carries:

- **environment** -- the integration and Home Assistant versions, the Python
  version, the configured time zone and unit system, and whether HACS is
  installed. No coordinates.
- **backend** -- the EMHASS URL (see redaction below), whether it looks like
  it came from add-on discovery or was typed in by hand, and a live probe
  taken at download time: the version EMHASS reports and its current
  `/get-config` response. If the add-on is down, this section says so instead
  of the download hanging or failing outright.
- **subentries** -- every deferrable load, thermal load and load group, in
  full, including their entity ids.
- **loads** -- live settings (subentries are only seeds), sequence cycles,
  daily and request runtime in seconds, start/stop and completion timestamps,
  battery lockouts, surplus budgets, and heat-pump building/COP/solar-gain inputs.
- **plan** -- all retained plan rows, including thermal temperatures,
  curtailment and hybrid inverter power, with their own `load_order`. This
  can differ from `deferrable_order`, which describes the last request, if
  an infeasible request left an older feasible plan in use.
- **last_run** -- action, status, timestamp, duration and per-stage timings.
- **runtime** -- a timestamped snapshot of control mode and blind sources,
  the last executor decision and rule/action trace, snow-cover evidence and
  scaling factor, demand-charge pricing and peak-meter intervals, outdoor
  temperature forecast and thermal blockers, ML training/fallback state,
  and scheduler price-horizon/day-ahead state. Each subsection reports its
  own error without preventing the others from downloading. Taking the
  snapshot does not advance load accounting or execute control actions.
- **savings**, **phase_guard**, **end_soc** -- the savings ledger and meter
  sources, phase readings and limits, and the terminal-SOC decision/reason.
- **entities** -- every entity id referenced anywhere in the config (not just
  the well-known fields -- this also walks profile options), and for each
  one: whether it exists, its current state, unit, device class and when it
  last changed, and whether the entity registry has it disabled.
- **custom_profiles** -- the contents of every custom profile YAML file
  under `emhass_companion/profiles/` in the Home Assistant config directory,
  so a broken one can be read without SSH access to the machine.
- **logs** -- the last ~200 lines this integration itself logged, at INFO
  level or above unless debug logging is turned on for
  `custom_components.emhass_companion`, in which case its debug reasoning
  (deferrable window derivation, end-SOC anchoring, forecast fallbacks, ...)
  is included too.
- **triage** -- a short, pre-computed list of the cheap findings (backend
  unreachable, a referenced entity missing or unavailable, no run has ever
  succeeded, the plan is stale, a profile failed to load), so a maintainer
  sees the verdict before reading the rest.

**What is redacted.** Latitude, longitude and altitude (EMHASS's own config
carries these) are replaced with `**REDACTED**`, as is any field whose name
looks like a credential (`password`, `token`, `api_key`, `secret`,
`Authorization`) -- wherever it appears, including in the request payload and
in the text of a custom profile. The EMHASS URL keeps its scheme, host and
port -- "wrong port" is a real, common misconfiguration and needs to stay
visible -- but loses any userinfo or query string a reverse proxy might have
added.

In a custom profile the redaction is a line scrub of `key: value` rather than
a reparse, so the file arrives with its comments, formatting and line
numbering intact even when it is too broken for the YAML parser to read. A
credential written inside an inline flow mapping (`{api_key: hunter2}`) is
the one shape this does not catch.

**What is deliberately not redacted**, because redacting it would defeat the
point of the bundle: entity ids, tariff prices, battery capacity and
deferrable load names, along with every non-credential field of the EMHASS
request payload. None of that is a secret, and it is exactly what a
maintainer needs to see.

**A source returns nothing, or the wrong values.** Call the
`emhass_companion.test_profile` action. It resolves the profile and returns
exactly what came back:

```yaml
action: emhass_companion.test_profile
data:
  profile: price/nordpool_custom
response_variable: result
```

Call it from an administrator account — the response carries the profile's
resolved EMHASS settings, so it is gated the same way diagnostics are.

## When a source stops reporting

Every entity this integration reads belongs to somebody else's integration,
and each read falls back on its own when one goes away — the SOC reverts to
the configured initial value, live PV simply is not blended, a dynamic grid
limit reverts to the static number. That is deliberate: one dead sensor must
not take the whole optimisation down. It also means the failure is invisible,
which is what `binary_sensor.*_source_readings_unavailable` exists to fix.

It turns on when any entity the config points at has been `unavailable` or
`unknown` for more than **15 minutes**, and a repair notice appears naming
them. Its attributes carry the detail:

| Attribute | |
|---|---|
| `blind_entities` | Everything currently unreadable |
| `blind_critical_entities` | The subset that has stood control down |
| `blind_since` | When the first of them went |
| `grace_period` | How long a reading may be gone before it counts |

Two things stop it crying wolf. Nothing is counted until Home Assistant has
finished starting, since most of the house reads `unavailable` while
integrations are still loading; and a reading must then stay gone for the
full grace period, so a Modbus inverter that drops its TCP connection and
reconnects a minute later is ignored.

**What happens to control.** If a *critical* reading is among them — the
battery SOC entity, or one of the entities your inverter profile writes to —
the battery is handed back to the inverter's own self-consumption logic and
the repair is raised as an error. Commanding it from a fallback SOC constant
that has no relationship to how full the battery actually is can push a full
battery or flatten an empty one. Deferrable loads keep following the plan:
those rows are not made unsafe by a missing battery reading, only less well
timed. Everything resumes on its own as soon as the readings come back —
there is nothing to acknowledge or reset.

**Where to look.** The entity ids in the repair tell you which integration to
go and check; a whole block of them going together is almost always one
connection rather than one sensor. Diagnostics reports the same entities with
much more context (whether each is registered, disabled, or merely
unavailable) under its `entities` section.

**A stored time could not be read.** A repair naming the setting (the day-ahead
fallback time, or a load's window or comfort band) means the value in the
configuration store was not a time this could parse — almost always a
hand-edited `.storage` or a backup restored from a different version. The
default is used meanwhile; open the relevant options or load form, set the time
again, and the repair clears itself.

**A heat topology saved in EMHASS.** The Companion no longer raises a repair
for this. Every request it sends sets an empty `heat_topology`, so a topology
saved in the EMHASS add-on cannot replace the loads the Companion plans. Any
older repair of this kind is removed when the integration loads. The topology
still applies to runs started from EMHASS's own UI. See
[Thermal loads](thermal_loads.md#emhass-heat-topology).

**EMHASS's own UI shows different values from the Companion's.** Expected. The
Companion sends its settings with every request through the API and does not
rely on what EMHASS has saved, and setup or reload no longer writes them there.
The *Last request to EMHASS* sensor shows what a run actually used. To make
EMHASS's UI and manual runs resemble the Companion's static settings, run the
**Write settings to EMHASS** action (read [what it
overwrites](guide/hub_controls.md#write-settings-to-emhass) first).

**"Settings were not written to EMHASS".** The action stopped before or at the
named step and changed nothing it did not confirm. Typical causes: EMHASS is
unreachable or returned an error (the message names the HTTP status; the body
is deliberately not shown), EMHASS returned an empty active configuration so
writing would have reset every other setting, or a profile no longer resolves
(fix it as under *A plan looks wrong* and try again).

**"Machine-learning load forecaster is not trained yet", after changing the time
step, load sensor, lag count or training history.** The Companion remembers the settings of its
last successful training. If the time step, load sensor, lag count, model or
history settings differ, the saved model is not used (with an automatic
*Training history*, a new recorder `purge_keep_days` changes the history too); runs fall back to the
sensor's recent readings until a new training succeeds, which happens
automatically once the sensor has enough history, or when you call the
`emhass_companion.train_load_forecaster` action. A model replaced or deleted inside EMHASS cannot be detected this
way. See [Settings ownership](settings_ownership.md#ml-settings-and-saved-model-compatibility).

**A plan looks wrong.** Enable the *Last request to EMHASS* sensor (disabled
by default) — its `payload` attribute is precisely what EMHASS was asked to
solve, and its `warnings` attribute flags problems such as a forecast that
does not reach the end of the horizon. Download diagnostics from the
integration page for the same thing plus profile state.

**Forecast coverage warnings.** EMHASS forward-fills a forecast that stops
short, so the plan looks healthy while being built on a price that
flat-lined. These warnings are how you find out.

**"Start as early as possible" changes nothing.** Check the debug line it logs
every run:

```
start-as-early-as-possible asking for 8750 Wh at 5683 W (87% of the block's
10013 Wh, keeping 13% to modulate with) in 22 timesteps, 7 of them run
```

The tail says which case you are in. `no margin -- it would not have narrowed
the window` means derating was tried and dropped: the tail slots the run would
have stopped needing were too weak to move the covering slot. That happens on a
**flat** block, where the run fills it whatever the margin (`credit_wh / peak`
is the slot count by construction), and on any block whose last slots are worth
less than the margin itself. If instead the margin was charged but the timestep
count is still the whole block, the load's configured power sits **below the
block's peak**, so no window covers the credited energy at all.

Setting *Energy needed* to less than the day's surplus gives the clamp something
firmer to work with — and it is delivered in full, never derated. See
[Surplus loads](surplus_loads.md#the-modulation-margin).

**Runs sometimes end without a feasible plan, or take very long.** The
optimiser's solver stops after a time limit (45 s by default) and accepts a plan
once it is within 1 % of the best possible cost. A long horizon, or many
deferrable loads and hot-water tanks, can need more time. Open **Configure →
Advanced settings** and raise *Solver time limit* (up to 240 s). *Solver accepted
gap* trades plan quality for speed: a higher value finishes sooner, a lower one
finds a better plan but takes longer. These values are sent with every run and
replace what is stored in EMHASS.

**"EMHASS solver reached its time limit"** (EMHASS status *Optimal (Incumbent)*).
The solver ran out of time but already held a plan that meets every constraint,
including the on/off decisions. The integration follows it as usual; it may
just not be the cheapest plan. Raise *Solver time limit* if this happens often.

**"EMHASS plan is a fallback, not a full solve"** (EMHASS status *Optimal
(Relaxed)*). The full problem could not be solved, so EMHASS dropped the on/off
decisions to find any plan at all. That plan may not be one the loads can
follow, so while control is on the battery goes back to self-consumption and
deferrable loads are switched off until a full solve succeeds.

**"The optimisation problem is infeasible."** EMHASS itself only says
"infeasible", for the whole problem. When that happens, the integration checks
the request it just sent and the repair issue names the most likely cause,
with the numbers. For example: right now the plan needs at least 11.1 kW (Car
10.0 kW and Dishwasher 1.1 kW already running and held at that power), but at
most 8.0 kW is available (grid 7.1 kW, solar 0 W, battery 893 W at 1 %
charge). The Home Assistant log lists every finding, and so do diagnostics
(`last_infeasibility`, plus a line in `triage`) and the *Last request to
EMHASS* sensor's `infeasibility` attribute. The issue clears itself on the
next run that solves.

The checks look for the patterns that actually turn out to cause this:

- loads held at their running power at the first timestep that the grid,
  solar and the battery's *stored* energy cannot supply,
- a battery too empty to cover the house load right now,
- a load that is reported as running but asked for no run time,
- a deferrable load whose window is narrower than its own run time,
- a hot-water tank floor from an older version of this integration: a tank that
  cannot reach its temperature floor in time even with its heater on the whole
  way. EMHASS holds that floor as a hard limit, so the integration now lowers
  such floors to what the heater can reach and raises a separate "cannot reach
  its hot-water target in time" warning instead (see below),
- forecast arrays that disagree on length or have gaps,
- power deficits or surpluses that no combination of grid, battery and
  inverter limits can cover.

A thermal room with a **Response delay** can also go infeasible when it starts
just above its minimum temperature: without knowing about heat already on its
way, EMHASS models the delay as unheated. Give such a load a **Running sensor**
that measures the room heating's power. Companion then sends the sensor's recent
average power as `prior_heat`, which you can see in the request in
diagnostics.

Each check names the EMHASS constraint it mirrors. They cannot prove a plan
*is* feasible, only find reasons it might not be.

When the issue says no specific cause was found, run the same checks yourself
on a diagnostics download (or on the `payload` attribute of the *Last request
to EMHASS* sensor) to see the full report:

```sh
python3 scripts/check_infeasibility.py diagnostics.json
```

The checks live in one standalone, dependency-free file,
[`custom_components/emhass_companion/infeasibility.py`](https://github.com/smefa/emhass-ha-companion/blob/main/custom_components/emhass_companion/infeasibility.py).
Outside a checkout, download that file alone and run it the same way:
`python3 infeasibility.py diagnostics.json`.
