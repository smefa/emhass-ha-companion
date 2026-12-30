# Handing over control

The integration can command your battery and switch your deferrable loads. It ships unable to do either, and that is deliberate: you almost certainly arrive with working automations, and handing control to a newly configured optimiser before watching it make sensible decisions is how a battery ends up charging at the day's peak price.

While **Control enabled** (for example `switch.emhass_companion_control_enabled`) is off, the executor still runs on every cycle and records exactly what it *would* have done (the action, the power, the reasoning, and the precise service calls) on **Battery action** (for example `sensor.emhass_companion_battery_action`). That is the migration path:

1. Configure everything and leave **Control enabled** off.
2. Watch **Battery action** (`sensor.emhass_companion_battery_action`) alongside your existing automations for a few days. Its `steps` attribute is the literal list of calls it would have made.
3. When you agree with its judgement, turn **Control enabled** on and retire the old automations.

**Battery control** is configured under **Configure → Inverter profile** by choosing an inverter profile. See [Inverter profile](../settings/inverter_profile.md) for what ships today and the **Scripts** fallback for any inverter not listed yet. This integration never talks to hardware directly; it only calls entities and services your own inverter integration already provides. Leave the profile unset and the battery is never touched.

**Deferrable loads** are switched only if you set a control entity on the load. Leave it empty and the load stays advisory: `binary_sensor.<load>_should_run` still tracks the plan, and acting on it remains your automation's job.

A control entity is a `switch` or an `input_boolean`: something that is turned *off* again as well as on, and whose state says whether the load is on right now. A script is neither: it reports `on` only while it is executing, and turning it off cancels the script rather than the appliance. If a script is what you need, leave the control entity empty and trigger the script from your own automation on `binary_sensor.<load>_should_run`.

## Safety behaviours

Each safety behaviour is covered by automated tests:

- **Staleness watchdog.** If a plan stops being refreshed for more than twice the recalculation interval, the executor stops following it and falls back to self-consumption. A stale plan describes a world that no longer exists.
- **Deadband.** An unchanged command is not reissued, so a slow bus is not hammered every cycle. The deadband never suppresses a *change of action* (a switch from charging to discharging is always sent) and never suppresses a command that is about to expire on the inverter's own clock; see a profile's `control.lifetime` in [docs/inverter_profile_template.yaml](../inverter_profile_template.yaml).
- **Manual override.** Setting **Mode** (for example `select.emhass_companion_mode`) to anything other than *Automatic* stops the executor from following both battery and load plans (even without an inverter profile) and holds the chosen steady state rather than competing with it. Scheduled optimisation solves continue normally in the background.
- **Handover on shutdown.** A profile that needs its control handed back (`control.restore_required`, the default) gets its `restore` action run when the control switch is turned off, on integration unload, and on Home Assistant shutdown, not only when a plan goes stale. This stops a persistent forced-charge command from outliving a restart.

A failed service call is recorded and retried on the next cycle rather than being marked as applied; otherwise the deadband would suppress the retry.
