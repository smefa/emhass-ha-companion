# Install

!!! tip "Watch: Complete Beginner Installation Guide"
    Follow along with our step-by-step video from install to your first plan and deferrable load:

    [![EMHASS Companion: Complete Beginner Installation Guide](../assets/video-installation-guide.png)](https://youtu.be/wtoHoIQpen8)

    **[▶ Watch on YouTube: Complete Beginner Installation Guide](https://youtu.be/wtoHoIQpen8)**

## What you need

- **Home Assistant 2026.7 or newer.** The Forecast.Solar solar source needs 2026.12 or newer (2026.12 also logs EMHASS being unreachable during add-on updates as information rather than an error).
- **EMHASS itself**, already installed and running (either the add-on or a container). EMHASS Companion talks to it; it does not include it.
- **EMHASS 0.18.9 or newer.** Battery reserve, heat pump maximum thermal power and heating curves require EMHASS 0.19.0 or newer.
- **EMHASS API token** for EMHASS 0.18.10 or later. For the EMHASS Supervisor add-on, keep the API address on port **5000** (port 8099 belongs to Supervisor ingress); for Docker or reverse-proxy setups, use the EMHASS API URL exposed to Home Assistant. Open EMHASS in the Home Assistant sidebar and select the key icon (**API token**), or set `emhass_api_token` in the add-on configuration and restart the add-on. Paste only the token into Companion, without `Bearer`.
- If you reach EMHASS through a custom domain or reverse proxy, add that hostname to the add-on option `emhass_allowed_hosts` (EMHASS 0.20+ refuses unknown server names with a 403).
- The **Marketplace** (**Settings → Marketplace**) to install the integration. It is built into Home Assistant from 2026.11. On 2026.7 to 2026.10, install [HACS](https://hacs.xyz/) instead and use it the same way. Nothing changes if you already use HACS: the Marketplace takes over from it automatically when you update to 2026.11.

Nothing else is required. No battery, no solar panels and no dynamic electricity tariff are all valid setups. You tell the integration what you actually have during setup.

## Installation steps

1. **Install and start EMHASS**, if you have not already (the add-on, or a container).
2. **Add this repository to the Marketplace**, then install **EMHASS Companion**. Either select the button below, or go to **Settings → Marketplace**, select **Add from link** in the upper-right corner, enter `https://github.com/smefa/emhass-ha-companion`, and select **Add**.

   <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=smefa&repository=emhass-ha-companion&category=integration" target="_blank">
     <img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open your Home Assistant instance and open a repository inside the Home Assistant Marketplace.">
   </a>

   The first time you open the Marketplace, you must select **I understand the risks and agree** before you can install. Installing needs administrator access, and adding a repository needs a GitHub connection (GitHub device sign-in).

   On Home Assistant 2026.10 or older, add this repository to HACS as a custom repository (category *Integration*) and install from HACS instead.

3. **Restart Home Assistant.**
4. Go to **Settings → Devices & Services → Add Integration**, and search for **EMHASS Companion**.

![The Add integration dialog, with EMHASS Companion found by typing "emha"](../assets/add-integration.png)

If you are running the EMHASS add-on, its address is filled in for you on the first screen.

## Next steps

- **[First-time setup](setup.md)**: walk through every screen of the setup wizard in order.
- **[Dashboard cards](dashboard_cards.md)**: add the built-in plan, load, tank, economy, fleet and reserve cards.
- **[Handing over control](handing_over_control.md)**: watch what Companion would do before letting it control your battery or loads.
