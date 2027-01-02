# Connection & API token

These settings tell EMHASS Companion where to reach your EMHASS server and how to authenticate. They appear during initial setup (**Connect to EMHASS**), when you choose **Reconfigure** on the integration entry, and when Home Assistant opens an authentication repair (**Update EMHASS API token**).

Using **Reconfigure** changes only the connection. All price, solar, load, battery, grid and load settings stay as you configured them.

![The Change the EMHASS connection dialog, with EMHASS address, API token, and Remove saved token](../assets/setup-reconfigure-address.png)

## Settings

| Setting | Plain-language meaning |
| --- | --- |
| **EMHASS address** | URL where Home Assistant can reach the EMHASS API, for example `http://192.168.1.10:5000` or an HTTPS reverse-proxy URL. Auto-filled when running the EMHASS Supervisor add-on (keep the add-on API on port **5000**, not ingress port 8099, and do not use `localhost` for a separate add-on container because `localhost` only reaches Home Assistant itself). |
| **API token** | Required for EMHASS 0.18.10 or later. Open EMHASS in the Home Assistant sidebar and select the key icon (**API token**), or set `emhass_api_token` in the add-on configuration and restart the add-on. Paste only the token, without `Bearer`. On Reconfigure, leave it untouched to keep the saved token for the same address; enter it again if you change the address. |
| **Remove saved token** *(Reconfigure only)* | Clears the stored token if your EMHASS server does not require authentication. Also clears anything entered in **API token** above. |

## Authentication repair

If EMHASS rejects your token (for example after rotating `emhass_api_token` in the add-on), Home Assistant creates a repair under **Settings → Repairs**. Opening it takes you directly to a single-field **Update EMHASS API token** form. Submitting the right token reloads Companion and clears the repair while keeping all other settings intact.

An authentication error never replaces your existing plan or appears as a failed optimisation. If EMHASS reports that authentication is not configured on the server side, fix `emhass_api_token` in EMHASS and restart the add-on first.

If you reach EMHASS through a custom domain or reverse proxy on EMHASS 0.20+, add that hostname to the add-on option `emhass_allowed_hosts` so EMHASS does not reject requests with HTTP 403.

## Built-in scheduler warning

On EMHASS 0.22.0+, Companion checks whether EMHASS's own built-in scheduler (`scheduler_enabled`) is turned on (at setup and periodically every 6 hours). If it is enabled, Home Assistant shows a warning repair because EMHASS can run optimisations independently alongside Companion. Disable it in EMHASS's settings (and reload Companion if you change it there directly), or run **Export settings to EMHASS** in Companion, which writes `scheduler_enabled: false`.
