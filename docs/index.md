# EMHASS Companion

A Home Assistant integration that makes [EMHASS](https://github.com/davidusb-geek/emhass) usable without writing YAML. Install the EMHASS add-on, install this integration, and walk through a short setup flow to schedule solar, batteries and controllable loads.

!!! tip "New here?"
    The **[User Guide](guide/index.md)** is a plain, screen-by-screen
    walkthrough — what each button and field does, nothing more. The rest of
    this site is the **technical reference**: the reasoning behind each
    setting, and how the integration works internally.

<style>
.docs-video-hero {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr);
  gap: 1.25rem;
  align-items: center;
  margin: 1.5rem 0;
  padding: 1.15rem 1.25rem;
  border: 1px solid var(--md-default-fg-color--lightest);
  border-left: 4px solid var(--md-primary-fg-color);
  border-radius: 0.5rem;
  background: var(--md-code-bg-color);
}
@media (max-width: 44rem) {
  .docs-video-hero {
    grid-template-columns: 1fr;
  }
}
.docs-video-hero__thumb {
  position: relative;
  display: block;
  overflow: hidden;
  border-radius: 0.4rem;
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.25);
  line-height: 0;
}
.docs-video-hero__thumb img {
  display: block;
  width: 100%;
  height: auto;
  transition: transform 0.2s ease;
}
.docs-video-hero__thumb:hover img,
.docs-video-hero__thumb:focus-visible img {
  transform: scale(1.02);
}
.docs-video-hero__play {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.14);
  transition: background 0.2s ease;
}
.docs-video-hero__thumb:hover .docs-video-hero__play,
.docs-video-hero__thumb:focus-visible .docs-video-hero__play {
  background: rgba(0, 0, 0, 0.04);
}
.docs-video-hero__play-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 3.6rem;
  height: 2.5rem;
  border-radius: 0.6rem;
  background: rgba(255, 0, 0, 0.92);
  color: #fff;
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.4);
  transition: transform 0.2s ease, background 0.2s ease;
}
.docs-video-hero__thumb:hover .docs-video-hero__play-badge,
.docs-video-hero__thumb:focus-visible .docs-video-hero__play-badge {
  transform: scale(1.08);
  background: #ff0000;
}
.docs-video-hero__play-badge svg {
  width: 1.4rem;
  height: 1.4rem;
  fill: currentColor;
}
.docs-video-hero__eyebrow {
  display: inline-block;
  margin: 0 0 0.45rem;
  padding: 0.15rem 0.5rem;
  border-radius: 999px;
  font-size: 0.68rem;
  font-weight: 700;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--md-primary-bg-color);
  background: var(--md-primary-fg-color);
}
.docs-video-hero__title {
  margin: 0 0 0.45rem;
  font-size: 1.05rem;
  font-weight: 700;
  line-height: 1.3;
  color: var(--md-default-fg-color);
}
.docs-video-hero__desc {
  margin: 0 0 0.9rem;
  font-size: 0.8rem;
  line-height: 1.5;
  color: var(--md-default-fg-color--light);
}
.docs-video-hero__cta {
  display: inline-flex;
  align-items: center;
  gap: 0.45rem;
  padding: 0.5rem 0.95rem;
  border-radius: 0.3rem;
  font-size: 0.8rem;
  font-weight: 600;
  text-decoration: none !important;
  color: var(--md-primary-bg-color) !important;
  background: var(--md-primary-fg-color);
}
.docs-video-hero__cta:hover,
.docs-video-hero__cta:focus-visible {
  opacity: 0.92;
}
.docs-video-hero__cta svg {
  width: 1rem;
  height: 1rem;
  fill: currentColor;
}
</style>

<div class="docs-video-hero">
  <a class="docs-video-hero__thumb" href="https://youtu.be/wtoHoIQpen8" target="_blank" rel="noopener noreferrer" aria-label="Watch Complete Beginner Installation Guide on YouTube">
    <img src="assets/video-installation-guide.png" alt="EMHASS Companion: Complete Beginner Installation Guide">
    <span class="docs-video-hero__play" aria-hidden="true">
      <span class="docs-video-hero__play-badge">
        <svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>
      </span>
    </span>
  </a>
  <div>
    <p class="docs-video-hero__eyebrow">Video walkthrough</p>
    <p class="docs-video-hero__title">Complete Beginner Installation Guide</p>
    <p class="docs-video-hero__desc">Follow the full setup from scratch: installing EMHASS and EMHASS Companion, connecting prices, solar, house load, battery and inverter, exploring the dashboard cards, and adding your first deferrable load.</p>
    <a class="docs-video-hero__cta" href="https://youtu.be/wtoHoIQpen8" target="_blank" rel="noopener noreferrer">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>
      Watch on YouTube
    </a>
  </div>
</div>

<style>
.docs-ai-search {
  margin: 1.5rem 0;
  padding: 1rem 1.25rem;
  border: 1px solid var(--md-default-fg-color--lightest);
  border-left: 4px solid var(--md-primary-fg-color);
  border-radius: 0.4rem;
  background: var(--md-code-bg-color);
}
.docs-ai-search__title {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  margin: 0 0 0.55rem;
  font-size: 0.85rem;
  font-weight: 700;
  color: var(--md-default-fg-color);
}
.docs-ai-search__title svg {
  width: 1.05rem;
  height: 1.05rem;
  fill: var(--md-primary-fg-color);
  flex-shrink: 0;
}
.docs-ai-search__form {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}
.docs-ai-search__input {
  flex: 1 1 16rem;
  min-width: 0;
  padding: 0.55rem 0.8rem;
  font: inherit;
  font-size: 0.82rem;
  color: var(--md-default-fg-color);
  background: var(--md-default-bg-color);
  border: 1px solid var(--md-default-fg-color--lighter);
  border-radius: 0.25rem;
}
.docs-ai-search__input:focus {
  outline: 2px solid var(--md-primary-fg-color);
  outline-offset: 1px;
  border-color: var(--md-primary-fg-color);
}
.docs-ai-search__button {
  padding: 0.55rem 1rem;
  font: inherit;
  font-size: 0.8rem;
  font-weight: 600;
  color: var(--md-primary-bg-color);
  background: var(--md-primary-fg-color);
  border: 0;
  border-radius: 0.25rem;
  cursor: pointer;
  white-space: nowrap;
}
.docs-ai-search__button:hover,
.docs-ai-search__button:focus-visible {
  opacity: 0.9;
}
.docs-ai-search__hint {
  margin: 0.45rem 0 0;
  font-size: 0.72rem;
  color: var(--md-default-fg-color--light);
}
</style>

<div class="docs-ai-search" role="search" aria-label="Ask the docs with Google AI">
  <p class="docs-ai-search__title">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2L14.4 9.6L22 12L14.4 14.4L12 22L9.6 14.4L2 12L9.6 9.6L12 2Z"/></svg>
    Ask the docs with Google AI
  </p>
  <form id="docs-ai-search-form" class="docs-ai-search__form" action="https://www.google.com/search" method="get" target="_blank" rel="noopener noreferrer">
    <input type="hidden" name="udm" value="50">
    <input id="docs-ai-search-q" type="hidden" name="q" value="site:smefa.github.io/emhass-ha-companion">
    <input id="docs-ai-search-input" class="docs-ai-search__input" type="search" placeholder="Ask a question, e.g. How do I set up a deferrable load?" aria-label="Question about EMHASS Companion documentation" required>
    <button class="docs-ai-search__button" type="submit">Ask Google AI</button>
  </form>
  <p class="docs-ai-search__hint">Opens Google AI Mode scoped to this documentation in a new tab.</p>
</div>

<script>
(function () {
  var form = document.getElementById("docs-ai-search-form");
  var input = document.getElementById("docs-ai-search-input");
  var hiddenQ = document.getElementById("docs-ai-search-q");
  if (!form || !input || !hiddenQ) return;
  form.addEventListener("submit", function (event) {
    var question = input.value.trim();
    if (!question) {
      event.preventDefault();
      input.focus();
      return;
    }
    hiddenQ.value = "site:smefa.github.io/emhass-ha-companion " + question;
  });
})();
</script>

## How it works

Home Assistant owns all state. EMHASS is treated as a **stateless calculator**: every run is sent its inputs and the Companion's settings through the API. EMHASS still keeps its own connection settings, a saved baseline configuration and any trained load-forecast model (see [Settings ownership](settings_ownership.md)).

```
                 Home Assistant                        EMHASS
  ┌────────────────────────────────────────┐        ┌──────────────────┐
  │ prices  ← your price integration       │        │                  │
  │ solar   ← your forecast integration    │──────▶ │   optimiser      │
  │ load    ← your power sensor            │ inputs │                  │
  │ battery ← your inverter integration    │ +      │                  │
  │                                        │settings│                  │
  │ plan sensors, deferrable schedules     │◀────── │  /api/v1/plan    │
  └────────────────────────────────────────┘  plan  └──────────────────┘
```

Three consequences worth knowing:

**Your existing integrations are the data sources.** This integration ships no API clients. Prices come from your Nord Pool / ENTSO-E / Tibber integration, solar from Solcast or Forecast.Solar, hardware from whatever inverter integration you already run. Reading Solcast's cached forecast attribute costs **zero** API calls, so re-optimising every few minutes never touches your daily quota. See [Data sources](data_sources.md).

**Configuration cannot drift.** The integration talks to EMHASS only through its HTTP API. Every optimisation request carries the static settings the integration owns, plus the live inputs, as runtime parameters, so what EMHASS has saved does not decide how a run behaves. Setup and reload no longer write any of your settings to EMHASS. (A consequence: EMHASS's own web UI can show values that differ from what the integration sends. The *Last request to EMHASS* diagnostic sensor is the authoritative record, and the **Write settings to EMHASS** action saves the static values there on request; see [Settings ownership](settings_ownership.md) and [Hub controls](guide/hub_controls.md#write-settings-to-emhass).)

**It ships unable to touch your hardware.** `switch.emhass_control_enabled` starts **off**. You almost certainly arrive with working automations; the integration computes and records what it *would* do so you can compare its judgement against your existing setup before handing anything over. See [Handing over control](handing_over_control.md).

## Requirements

- Home Assistant 2026.7 or newer. Home Assistant 2026.12 or newer adds the Forecast.Solar solar source, and logs EMHASS being unreachable (for example during an add-on update) as information rather than an error.
- **EMHASS 0.18.9 or newer** — Companion reads the optimisation plan through the JSON API. Battery reserve, heat pump maximum thermal power and heating curves require EMHASS 0.19.0 or newer. If you reach EMHASS through a custom domain or reverse proxy, add that name to the add-on option `emhass_allowed_hosts` (EMHASS 0.20+ refuses unknown server names with a 403).

Nothing else is required. No battery, no solar, no dynamic tariff and no supported inverter are each valid configurations.

## Installation

1. Install and start EMHASS (the add-on, or a container).
2. Add this repository to the Marketplace, then install **EMHASS Companion**. Either select the button below, or go to **Settings → Marketplace**, select **Add from link**, and enter `https://github.com/smefa/emhass-ha-companion`. (Home Assistant 2026.10 and older: add this repository to HACS as a custom repository, category Integration, and install from there.)

   <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=smefa&repository=emhass-ha-companion&category=integration" target="_blank">
     <img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open your Home Assistant instance and open a repository inside the Home Assistant Marketplace.">
   </a>

3. Restart Home Assistant.
4. **Settings → Devices & Services → Add Integration → EMHASS Companion**.

The add-on's address is filled in automatically if it is running.

## Where to go next

- **[Setup](setup.md)** — the config flow, composing tariffs from raw spot prices, and how the schedule is chosen.
- **[Deferrable loads](deferrable_loads.md)** and **[Thermal loads](thermal_loads.md)** — the entities each load type creates, on-demand loads, and calibration advice. **[Surplus loads](surplus_loads.md)** covers loads that only ever run on spare solar.
- **[Dashboard cards](dashboard_cards.md)** — the plan overview and per-load cards that register automatically.
- **[Entities](entities.md)** — the full list of sensors, switches and controls.
- **[Cost and savings](savings.md)** — what today actually cost, what it saved against a house with no solar and no battery, and what the next 24 hours look like.
- **[Handing over control](handing_over_control.md)** — the migration path and safety behaviours.
- **[Inverter control](inverter_control.md)** — configuring battery control: profiles available today, and the scripts fallback for any inverter. Fronius GEN24 owners want the [scripts recipe](fronius_gen24_scripts.md).
- **[Several batteries and inverters](multiple_inverters.md)** — planning and controlling more than one battery or inverter.
- **[Network tariffs](network_tariffs.md)** — time-of-day network fees and demand (capacity) charges, for operators that bill more than a flat per-kWh rate.
- **[Data sources](data_sources.md)** and **[Writing a profile](profiles.md)** — what ships built in, and how to add your own.
- **[Troubleshooting](troubleshooting.md)** — isolating a data source, diagnosing a wrong-looking plan, resolving an infeasible optimisation.

## Contributing

Development setup, tests and translations are in [CONTRIBUTING.md](https://github.com/smefa/emhass-ha-companion/blob/main/CONTRIBUTING.md).

## Licence

Copyright (C) 2026 Tomas Smedberg.

Licensed under the GNU Affero General Public License, version 3 or later ([LICENSE](https://github.com/smefa/emhass-ha-companion/blob/main/LICENSE)). It comes with no warranty. If you run a modified version as a network service, the AGPL requires you to offer that service's users the modified source.

Not affiliated with the EMHASS project, which is licensed separately. This integration talks to EMHASS over HTTP and includes none of its code.
