# Several batteries or inverters (beta)

For a site with more than one inverter, for example two AC-coupled battery
inverters, or a solar-only inverter next to a battery one. This is a beta:
read-only use is safe, and anything that writes to hardware is off until you
switch it on yourself.

Needs EMHASS 0.19.0 or newer (the add-on is told to plan several batteries).

## Turn it on

**Settings → Devices & Services → EMHASS Companion → Configure → Advanced
settings → Several batteries or inverters (beta)**.

This adds an **Add inverter (beta)** entry to the integration's **Add**
menu, and gives your existing inverter a row of its own on the integration
page (named after its inverter profile without the connection part, or "Inverter 1"). Turning it off
again keeps the inverters you already added.

## The first inverter

The first inverter is the one you set up in the normal wizard. Its row on the
integration page opens the same **Battery**, **Inverter limits** and
**Inverter profile** questions as **Configure**, plus **Name**, which only
changes the label. They are the same settings either way, so use whichever you
like. On a multi-inverter install, **Configure** no longer lists these three
questions; its **Primary inverter** entry points to the row instead.
**Solar forecast** stays under **Configure**. Deleting the row loses
nothing: it comes back the next time Home Assistant starts or the
integration reloads, and **Add → Restore primary inverter** brings it back
right away.

## Add another inverter

**Add → Add inverter (beta)**:

1. **Name**, and tick what is behind this inverter: a battery, solar, or both.
   A solar-only inverter can also take over the solar array you already
   configured (**Move the existing solar array to this inverter**).
2. **Battery on this inverter** — usable capacity, maximum charge and
   discharge power, and the battery's charge level sensor. A **Battery power
   sensor** is optional for plans but needed by the dashboard card and by
   the phase guard. Tick **That sensor is positive when charging** only if
   yours is the other way round. Everything under *Advanced settings* starts
   from the first battery's values.
3. **Solar forecast for this inverter** — where this inverter's panels get
   their forecast from. The first inverter's EMHASS-made forecast cannot be
   shared with several inverters, so pick another source first if you hit
   that message.
4. **Inverter limits** — maximum AC output and input, and **Fuse phase**.
5. **Control this battery** — an inverter profile, or leave it blank to keep
   this battery advisory: the plan is shown and nothing is written.

Use **Edit inverter** on the entry to change any of this later.

## What you get

On the integration's device:

- **Planned power of …**, **Planned level of …**, **Energy charged into …
  today** and **Energy discharged from … today** for every battery.
- **Planned AC power of …** for every inverter.
- **Opposing battery flow** — how much power is being charged into one
  battery while another discharges. Nothing is wrong with the number, but if
  it stays high for hours, one battery is just feeding the other and you
  lose the round-trip efficiency.
- Per-battery **… control enabled**, and **Fleet control armed** (below).

The **[Batteries and inverters card](dashboard_cards.md#batteries-and-inverters-card)**
draws all of it.

## Letting it control the batteries

Four things must be on before anything is written to a battery:

1. An inverter profile is chosen for that battery.
2. **Control enabled** (the master switch).
3. **Fleet control armed**.
4. For every battery after the first, its own **… control enabled** switch.

All of them start **off**. Arming is tied to your setup: add, remove or
re-point a battery or inverter and the arming is withdrawn, so you have to
confirm again. Updating the integration on an already running site does not
change any of the switches.

If two inverters would write to the same entity, neither is controlled.

## Fuse protection

With several inverters the phase guard looks at all batteries together. Give
each inverter its **Fuse phase**, and every battery a power sensor. A battery
without both is handed back to its inverter's own control. See
**[Dynamic grid limits](../grid_limits.md#several-inverters)**.

## Growatt SPA

**Growatt SPA 3000–6000TL-BL (Growatt Modbus TCP)** is a ready-made profile
for AC-coupled Growatt SPA inverters, one profile per inverter. It needs the
Growatt Modbus TCP integration (not the Growatt cloud one) and is untested:
tell us how it goes. See **[Inverter control](inverter_control.md)**.
