"""The profile document schema.

This schema is a **public API**. Contributors write profiles against it, and users
drop their own into ``/config/emhass_companion/profiles/``. Every profile declares
``version: 1``; changing the meaning of an existing key requires a version bump and
a documented migration, not a silent redefinition.

A profile is data, never code. It describes *where* to read from and *how* to map
the result -- it does not describe control flow. When a source cannot be expressed
declaratively, the escape hatch is a ``template`` source, not a new keyword.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector
import voluptuous as vol

from ..const import (
    ACTION_ALLOW_GRID_CHARGE,
    ACTION_BLOCK_GRID_CHARGE,
    ACTION_CURTAIL,
    ACTION_UNCURTAIL,
    CONTROL_ARCHETYPES,
    CONTROL_DISPATCH_MODES,
    CONTROL_LIFETIMES,
    CURTAIL_MODES,
    DEFAULT_CONTROL,
    INVERTER_ACTIONS,
    MODE_SELF_CONSUME,
    PERCENT_UNITS,
    POWER_UNITS,
    PROFILE_KIND_INVERTER,
    PROFILE_KIND_NETWORK,
    PROFILE_KINDS,
    PROFILE_SCHEMA_VERSION,
    SOURCE_TYPE_ATTRIBUTES,
    SOURCE_TYPE_SERVICE,
    SOURCE_TYPE_TEMPLATE,
    SOURCE_TYPES,
    STEP_OVERRIDES,
    TOU_DST_CLAMP,
    TOU_DST_POLICIES,
    UNIT_CELSIUS,
    UNIT_CURRENCY_PER_KWH,
    UNIT_WATTS,
    USER_TUNABLE_CONTROL,
)
from ..forms import with_advanced


class ProfileError(Exception):
    """A profile document is invalid or cannot be used."""


def _validate_selector(config: Any) -> dict[str, Any]:
    """Validate a Home Assistant selector definition, keeping the raw dict.

    The dict form is kept rather than an instantiated Selector so that a profile
    stays serialisable for diagnostics; the instance is built when a config flow
    step actually renders the field.
    """
    if not isinstance(config, dict):
        raise vol.Invalid("selector must be a mapping")
    selector.validate_selector(config)
    return config


def _empty_block(schema: Any) -> Any:
    """Treat a null block as an empty one.

    ``limits:`` with every line commented out parses as ``None``, not as an
    empty mapping. That is an ordinary thing to do while writing a profile, and
    being told "expected dict" for it is a poor way to find out.
    """
    return vol.All(lambda value: {} if value is None else value, schema)


def _empty_list_block(schema: Any) -> Any:
    """:func:`_empty_block`'s counterpart for a block that is a list, not a mapping."""
    return vol.All(lambda value: [] if value is None else value, schema)


OPTION_SCHEMA = vol.Schema(
    {
        vol.Optional("name"): cv.string,
        vol.Optional("description"): cv.string,
        vol.Optional("required", default=True): cv.boolean,
        vol.Optional("default"): vol.Any(bool, cv.string, int, float, list, dict, None),
        # Candidate entity ids, best first. The config flow pre-fills the field
        # with the first one that actually exists, so a user who has already
        # told us which inverter they own normally reads a filled-in form
        # rather than typing entity ids.
        #
        # This is deliberately *not* detection: it runs after the profile has
        # been chosen, so a wrong guess is a visibly wrong entity id in a form
        # field, never a silently wrong control model.
        vol.Optional("suggest", default=[]): vol.All(cv.ensure_list, [cv.string]),
        vol.Required("selector"): _validate_selector,
        # Moves the option into the form's collapsed Advanced section. Only for
        # options that are valid untouched -- see _check_advanced_has_default.
        vol.Optional("advanced", default=False): cv.boolean,
    }
)


def _check_advanced_has_default(option: dict[str, Any]) -> dict[str, Any]:
    """A hidden option must not be one the user has to answer.

    A collapsed section that is never opened submits only defaults, so an
    advanced option that is required and has none would fail the whole form
    with the user unable to see why.
    """
    if option["advanced"] and option["required"] and "default" not in option:
        raise vol.Invalid("an advanced option must have a default or be required: false")
    return option


OPTION_SCHEMA = vol.All(OPTION_SCHEMA, _check_advanced_has_default)


def _template_str(value: Any) -> str:
    if isinstance(value, str) and ("{{" in value or "{%" in value):
        return value
    raise vol.Invalid("expected a template string")


def _number_or_template(*, min_value: float, max_value: float | None = None) -> Any:
    validator = (
        vol.All(vol.Coerce(float), vol.Range(min=min_value, max=max_value))
        if max_value is not None
        else vol.All(vol.Coerce(float), vol.Range(min=min_value))
    )
    return vol.Any(validator, _template_str)


def _optional_int_or_template(*, min_value: int) -> Any:
    return vol.Any(None, vol.All(vol.Coerce(int), vol.Range(min=min_value)), _template_str)


TOU_SCHEMA = vol.Schema(
    {
        vol.Optional("horizon_hours", default=24.0): _number_or_template(
            min_value=1, max_value=168
        ),
        vol.Optional("charge_threshold_w", default=100.0): _number_or_template(min_value=0),
        vol.Optional("discharge_threshold_w", default=100.0): _number_or_template(min_value=0),
        vol.Optional("grid_charge_threshold_w", default=100.0): _number_or_template(min_value=0),
        vol.Optional("max_windows"): _optional_int_or_template(min_value=1),
        vol.Optional("split_at_midnight", default=True): cv.boolean,
        vol.Optional("midnight_end", default="24:00"): vol.In(("24:00", "23:59")),
        vol.Optional("include_idle", default=False): cv.boolean,
        vol.Optional("merge_adjacent", default=True): cv.boolean,
        vol.Optional("dst_policy", default=TOU_DST_CLAMP): vol.In(TOU_DST_POLICIES),
    }
)

# The semantics of the command, as opposed to its content. `actions:` says what
# to write; this says what the number means and how long the write survives --
# which is what the executor needs in order to decide *when* to write.
CONTROL_SCHEMA = vol.Schema(
    {
        vol.Optional("archetype", default=DEFAULT_CONTROL["archetype"]): vol.In(CONTROL_ARCHETYPES),
        vol.Optional("dispatch", default=DEFAULT_CONTROL["dispatch"]): vol.In(
            CONTROL_DISPATCH_MODES
        ),
        vol.Optional("tou"): _empty_block(TOU_SCHEMA),
        vol.Optional("power_unit", default=DEFAULT_CONTROL["power_unit"]): vol.In(POWER_UNITS),
        # Rated power, required to express a setpoint as a percentage of it.
        # A template, so it can read the inverter's own reported rating.
        vol.Optional("rated_power_w"): vol.Any(vol.Coerce(float), cv.string),
        # True when one value carries direction as well as magnitude. The sign
        # follows EMHASS's convention (positive = discharge) unless inverted.
        vol.Optional("signed", default=DEFAULT_CONTROL["signed"]): cv.boolean,
        # For hardware that calls charging positive (SolarEdge's battery power,
        # Victron's grid setpoint) rather than EMHASS's discharge-positive.
        vol.Optional("invert_sign", default=DEFAULT_CONTROL["invert_sign"]): cv.boolean,
        # Multiplier applied to charge magnitude only, to cover conversion loss
        # between what is asked for and what reaches the cells.
        vol.Optional("charge_boost", default=DEFAULT_CONTROL["charge_boost"]): vol.All(
            vol.Coerce(float), vol.Range(min=0.5, max=2.0)
        ),
        vol.Optional("round_to", default=DEFAULT_CONTROL["round_to"]): vol.All(
            vol.Coerce(float), vol.Range(min=0)
        ),
        vol.Optional("lifetime", default=DEFAULT_CONTROL["lifetime"]): vol.In(CONTROL_LIFETIMES),
        vol.Optional("duration_min", default=DEFAULT_CONTROL["duration_min"]): vol.All(
            vol.Coerce(float), vol.Range(min=1)
        ),
        vol.Optional("deadband_w", default=DEFAULT_CONTROL["deadband_w"]): vol.All(
            vol.Coerce(float), vol.Range(min=0)
        ),
        # A floor on how often this profile may write at all, for buses that do
        # not tolerate being hammered.
        vol.Optional(
            "min_write_interval_s", default=DEFAULT_CONTROL["min_write_interval_s"]
        ): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Optional("restore_required", default=DEFAULT_CONTROL["restore_required"]): cv.boolean,
        # A `restore` that renders to no call at all is the user's choice to
        # leave the inverter alone, not an unset target to fall back from.
        vol.Optional(
            "restore_may_be_empty", default=DEFAULT_CONTROL["restore_may_be_empty"]
        ): cv.boolean,
        # What a `curtail`/`uncurtail` write targets, and in what unit --
        # separate from `power_unit` because the register a curtailment limit
        # lives in is frequently not the same one the battery setpoint does.
        vol.Optional("curtail_mode", default=DEFAULT_CONTROL["curtail_mode"]): vol.In(
            CURTAIL_MODES
        ),
        vol.Optional("curtail_unit", default=DEFAULT_CONTROL["curtail_unit"]): vol.In(POWER_UNITS),
    }
)

# `detect` gates whether the config flow offers this profile at all. Showing a
# Solcast profile to someone without Solcast installed is the exact kind of
# "which of these thirty knobs applies to me" problem this integration exists
# to remove.
DETECT_SCHEMA = vol.Schema(
    {
        vol.Optional("integration"): cv.string,
        vol.Optional("any_integration"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("always", default=False): cv.boolean,
        # An action the source needs, as domain.service. Offered only when it
        # is registered, for an integration that gained it in a later release.
        vol.Optional("service"): cv.string,
    }
)

# Every field here may be a template, so that a profile can expose the choice of
# field or unit scaling as a user option instead of shipping one variant per
# combination. Values are coerced to float after rendering.
SERIES_SCHEMA = vol.Schema(
    {
        vol.Required("time"): cv.string,
        vol.Required("value"): cv.string,
        vol.Optional("scale", default=1.0): vol.Any(vol.Coerce(float), cv.string),
        vol.Optional("offset", default=0.0): vol.Any(vol.Coerce(float), cv.string),
    }
)

SOURCE_SCHEMA = vol.Schema(
    {
        vol.Required("type"): vol.In(SOURCE_TYPES),
        # attributes
        vol.Optional("entity"): cv.string,
        vol.Optional("attributes"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("forecast_attributes"): vol.All(cv.ensure_list, [cv.string]),
        # service
        vol.Optional("service"): cv.string,
        vol.Optional("data"): dict,
        vol.Optional("for_days"): vol.All(cv.ensure_list, [vol.Coerce(int)]),
        vol.Optional("response_path"): cv.string,
        # template
        vol.Optional("value"): cv.string,
    }
)

ACTION_STEP_SCHEMA = vol.Schema(
    {
        vol.Required("service"): cv.string,
        vol.Optional("id"): cv.string,
        vol.Optional("when"): vol.Any(bool, cv.string),
        vol.Optional("required_target"): cv.boolean,
        vol.Optional("continue_on_error"): cv.boolean,
        vol.Optional("skip_if_unchanged"): cv.boolean,
        vol.Optional("override"): vol.In(STEP_OVERRIDES),
        vol.Optional("min_remaining_s"): _number_or_template(min_value=0),
        vol.Optional("clamp_duration_to_slot"): cv.string,
        vol.Optional("target"): dict,
        vol.Optional("data"): dict,
    }
)

ACTION_BLOCK_SCHEMA = vol.Schema(
    {
        vol.Optional("vars", default={}): _empty_block(vol.Schema({cv.string: object})),
        vol.Required("steps"): vol.All(cv.ensure_list, [ACTION_STEP_SCHEMA]),
    }
)


def _action_defined(actions: Mapping[str, Any], name: str) -> bool:
    entry = actions.get(name)
    if isinstance(entry, Mapping):
        return bool(entry.get("steps"))
    return bool(entry)


def _validate_source(source: dict[str, Any]) -> dict[str, Any]:
    """Enforce the per-type required keys.

    voluptuous cannot express "required only when type is X", and a profile that
    silently resolves to an empty series is far worse than one that refuses to
    load: an empty price series produces a plan, just a meaningless one.
    """
    source_type = source["type"]
    required: tuple[str, ...] = {
        SOURCE_TYPE_ATTRIBUTES: ("entity", "attributes"),
        SOURCE_TYPE_SERVICE: ("service",),
        SOURCE_TYPE_TEMPLATE: ("value",),
    }[source_type]
    if missing := [key for key in required if not source.get(key)]:
        raise vol.Invalid(f"source type '{source_type}' requires: {', '.join(missing)}")
    if source.get("forecast_attributes") and source_type != SOURCE_TYPE_ATTRIBUTES:
        raise vol.Invalid("'forecast_attributes' is only valid for source type 'attributes'")
    return source


def _validate_inverter(document: dict[str, Any]) -> dict[str, Any]:
    """Cross-field rules for an inverter profile.

    Every rule here exists because breaking it produces a write to real
    hardware that is wrong rather than absent -- a percentage sent as watts, a
    forced charge that outlives its plan, a battery left in forced mode because
    nothing could hand control back.
    """
    if not document.get("actions"):
        raise vol.Invalid("inverter profiles require an 'actions' block")

    if unknown := sorted(set(document["actions"]) - set(INVERTER_ACTIONS)):
        raise vol.Invalid(
            f"unknown action(s): {', '.join(unknown)}; "
            f"the defined set is: {', '.join(sorted(INVERTER_ACTIONS))}"
        )

    # A version 1 profile predates `control:` entirely. Giving it the defaults
    # reproduces the behaviour it had before the block existed, rather than
    # forcing a migration on profiles that already work.
    control = {**DEFAULT_CONTROL, **(document.get("control") or {})}
    document["control"] = control

    if control["power_unit"] in PERCENT_UNITS and not control.get("rated_power_w"):
        raise vol.Invalid(
            f"power_unit '{control['power_unit']}' expresses the setpoint as a "
            "proportion of the inverter's rating, so 'rated_power_w' is required "
            "-- without it there is nothing to take a percentage of"
        )

    # Restoring is the only thing standing between a persistent-register
    # inverter and being left in forced mode indefinitely.
    actions = document["actions"]
    if control["restore_required"] and not (
        _action_defined(actions, "restore") or _action_defined(actions, MODE_SELF_CONSUME)
    ):
        raise vol.Invalid(
            "restore_required is set, so this profile must define either a "
            "'restore' or a 'self_consume' action; without one nothing can hand "
            "control back to the inverter on shutdown"
        )

    # Anything that can be switched on must be switchable off. An export limit
    # left in place because a profile defines `curtail` but not `uncurtail` is
    # the same failure mode as a battery with no `restore` -- silent, and it
    # costs money instead of just looking wrong.
    for on_action, off_action in (
        (ACTION_CURTAIL, ACTION_UNCURTAIL),
        (ACTION_ALLOW_GRID_CHARGE, ACTION_BLOCK_GRID_CHARGE),
    ):
        has_on, has_off = (
            _action_defined(actions, on_action),
            _action_defined(actions, off_action),
        )
        if has_on != has_off:
            defined, missing = (on_action, off_action) if has_on else (off_action, on_action)
            raise vol.Invalid(
                f"profile defines '{defined}' but not '{missing}' -- anything this "
                "profile can turn on must be definable to turn back off"
            )

    return document


def _validate_network(document: dict[str, Any]) -> dict[str, Any]:
    """Cross-field rule for a network (grid operator tariff) profile.

    A network profile is a fourth structural shape: unlike every other kind it
    has neither a ``source`` (it fetches nothing of its own) nor an ``emhass``
    block (it delegates nothing to EMHASS's own forecasting) -- it exists
    purely to contribute a calendar, energy-price bands and/or a demand-charge
    description. The three blocks below are deliberately left as permissive
    dicts/lists in the flat schema rather than fully typed here: every field in
    them may be a template (see ``network_tariffs_plan.md``'s profile schema),
    and voluptuous cannot validate a document that still contains unrendered
    Jinja. The real structural validation happens in ``network_calendar.py``,
    at the point each profile is actually resolved -- the same split
    ``emhass:`` settings already use via ``resolve_settings``.
    """
    singular = document.get("demand_charge")
    plural = document.get("demand_charges")
    if singular and plural:
        raise vol.Invalid("Define either 'demand_charge' or 'demand_charges', not both")
    if not (
        document.get("energy_bands")
        or document.get("energy_bands_template")
        or singular
        or plural
        or document.get("capacity_limit")
        or document.get("flat_demand_charge") is not None
    ):
        raise vol.Invalid(
            "'network' profile must define at least one of 'energy_bands', "
            "'energy_bands_template', "
            "'demand_charge', 'demand_charges', 'flat_demand_charge' or "
            "'capacity_limit'; it currently "
            "contributes nothing"
        )
    return document


def _validate_profile(document: dict[str, Any]) -> dict[str, Any]:
    """Cross-field rules that the flat schema cannot express."""
    kind = document["kind"]

    if kind == PROFILE_KIND_INVERTER:
        return _validate_inverter(document)
    if kind == PROFILE_KIND_NETWORK:
        return _validate_network(document)

    # Source profiles either fetch a series themselves, or delegate the forecast
    # to EMHASS's own methods via `emhass:` settings (that is how "user has no
    # price integration at all" stays a first-class configuration). Doing
    # neither means the profile contributes nothing.
    if not document.get("source") and not document.get("emhass"):
        raise vol.Invalid(
            f"'{kind}' profile must define either a 'source' block or an "
            "'emhass' block; it currently contributes nothing"
        )

    if document.get("source"):
        _validate_source(document["source"])
        if document["source"]["type"] != SOURCE_TYPE_TEMPLATE and not document.get("series"):
            raise vol.Invalid("a 'series' mapping is required unless the source type is 'template'")
    return document


PROFILE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("name"): cv.string,
            vol.Required("kind"): vol.In(PROFILE_KINDS),
            vol.Required("version"): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=PROFILE_SCHEMA_VERSION)
            ),
            # Revision of this profile's own content, independent of the schema
            # `version`. Bump it whenever the profile's behaviour changes.
            vol.Optional("revision", default=1): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Optional("description"): cv.string,
            vol.Optional("notes"): cv.string,
            # Inverter metadata. Display only -- `brand` groups the picker and
            # `requires` names the integration the profile needs, which is the
            # only defence against someone choosing their brand when what they
            # have installed is the read-only cloud integration of the same name.
            vol.Optional("brand"): cv.string,
            vol.Optional("models", default=[]): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("requires"): cv.string,
            vol.Optional("docs"): cv.string,
            # Set on a profile written from the integration's source and the
            # inverter's register map, but never run against the hardware. It
            # is carried into the picker label and the top of the setup form,
            # because the alternative -- a profile that looks exactly as
            # trustworthy as a validated one -- makes the first person to try
            # it an unwitting tester of writes to their own battery.
            vol.Optional("untested", default=False): cv.boolean,
            # Inverter profiles are always offered; the user picks their own
            # hardware. `detect` remains for source profiles, where "is Solcast
            # installed" is a question the integration domain genuinely answers.
            vol.Optional("detect", default={}): DETECT_SCHEMA,
            vol.Optional("options", default={}): vol.Schema({cv.string: OPTION_SCHEMA}),
            # source profiles
            vol.Optional("source"): SOURCE_SCHEMA,
            vol.Optional("series"): SERIES_SCHEMA,
            vol.Optional("unit"): vol.In([UNIT_WATTS, UNIT_CURRENCY_PER_KWH, UNIT_CELSIUS]),
            # `_empty_block` rather than a bare `dict` throughout: commenting
            # out every line of a block leaves the key present with a null
            # value, which is a likely thing for a profile author to do and a
            # baffling thing to be told is "expected dict".
            vol.Optional("emhass", default={}): _empty_block(dict),
            # inverter profiles
            vol.Optional("control", default={}): _empty_block(CONTROL_SCHEMA),
            vol.Optional("vars", default={}): _empty_block(vol.Schema({cv.string: object})),
            vol.Optional("sensors", default={}): _empty_block(vol.Schema({cv.string: cv.string})),
            vol.Optional("limits", default={}): _empty_block(dict),
            vol.Optional("actions", default={}): vol.Schema(
                {
                    cv.string: vol.Any(
                        ACTION_BLOCK_SCHEMA, vol.All(cv.ensure_list, [ACTION_STEP_SCHEMA])
                    )
                }
            ),
            # network profiles -- see _validate_network for why these stay loose
            vol.Optional("calendar", default={}): _empty_block(dict),
            vol.Optional("energy_bands", default=[]): _empty_list_block(
                vol.All(cv.ensure_list, [dict])
            ),
            vol.Optional("energy_bands_template"): cv.string,
            vol.Optional("demand_charge", default={}): _empty_block(dict),
            vol.Optional("demand_charges", default=[]): _empty_list_block(
                vol.All(cv.ensure_list, [dict])
            ),
            vol.Optional("capacity_limit", default={}): _empty_block(dict),
            # A single kr/kW priced across the whole horizon, with no window
            # and no peak memory -- see builtin/network/manual_demand_charge.
            # A template or a number, rendered by resolve_network.
            vol.Optional("flat_demand_charge"): vol.Any(cv.string, vol.Coerce(float)),
        }
    ),
    _validate_profile,
)


@dataclass(slots=True)
class Profile:
    """A validated profile document."""

    key: str
    """Filename stem. Stable identifier stored in the config entry."""

    path: str
    kind: str
    name: str
    document: dict[str, Any]
    is_builtin: bool = True

    # -- metadata -------------------------------------------------------------

    @property
    def description(self) -> str | None:
        return self.document.get("description")

    @property
    def notes(self) -> str | None:
        return self.document.get("notes")

    @property
    def options(self) -> dict[str, dict[str, Any]]:
        return self.document.get("options", {})

    @property
    def detect(self) -> dict[str, Any]:
        return self.document.get("detect", {})

    @property
    def source(self) -> dict[str, Any] | None:
        return self.document.get("source")

    @property
    def series_map(self) -> dict[str, Any] | None:
        return self.document.get("series")

    @property
    def unit(self) -> str | None:
        return self.document.get("unit")

    @property
    def emhass_settings(self) -> dict[str, Any]:
        return self.document.get("emhass", {})

    @property
    def brand(self) -> str | None:
        return self.document.get("brand")

    @property
    def models(self) -> list[str]:
        return self.document.get("models", [])

    @property
    def requires(self) -> str | None:
        """The integration this profile needs, shown next to its name."""
        return self.document.get("requires")

    @property
    def untested(self) -> bool:
        """Whether this profile has never been run against real hardware.

        Written from the integration's source and the register map, but not
        confirmed by anyone who owns the inverter. Surfaced in the picker and
        on the setup form so that trying it is a choice rather than a surprise.
        """
        return bool(self.document.get("untested"))

    @property
    def control(self) -> dict[str, Any]:
        """Command semantics, with every default filled in."""
        return {**DEFAULT_CONTROL, **self.document.get("control", {})}

    def control_for(self, options: Mapping[str, Any] | None) -> dict[str, Any]:
        """:attr:`control`, with the user's write-frequency options laid over it.

        A profile opts in by declaring an option named like the control key
        (``deadband_w``, ``min_write_interval_s``, ``round_to``); the user's value
        then wins over the profile's own.
        """
        control = self.control
        for key in USER_TUNABLE_CONTROL:
            value = (options or {}).get(key)
            if isinstance(value, bool) or value in (None, ""):
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if number >= 0:
                control[key] = number
        return control

    def defines(self, action: str) -> bool:
        """Whether this profile can perform ``action``.

        The set of actions a profile defines is its capability list -- a
        profile with no ``force_charge`` is saying its hardware cannot be
        commanded to charge at a given power, which the executor reports rather
        than papers over.
        """
        return bool(self.action_steps(action))

    @property
    def vars(self) -> dict[str, Any]:
        return self.document.get("vars", {})

    def action_steps(self, action: str) -> list[dict[str, Any]] | None:
        entry = self.document.get("actions", {}).get(action)
        if entry is None:
            return None
        if isinstance(entry, Mapping):
            return entry.get("steps", [])
        return entry

    def action_vars(self, action: str) -> dict[str, Any]:
        merged = dict(self.vars)
        entry = self.document.get("actions", {}).get(action)
        if isinstance(entry, Mapping):
            merged.update(entry.get("vars") or {})
        return merged

    @property
    def sensors(self) -> dict[str, str]:
        return self.document.get("sensors", {})

    @property
    def limits(self) -> dict[str, Any]:
        return self.document.get("limits", {})

    @property
    def actions(self) -> dict[str, list[dict[str, Any]] | dict[str, Any]]:
        return self.document.get("actions", {})

    @property
    def produces_series(self) -> bool:
        return self.source is not None

    @property
    def includes_forecast(self) -> bool:
        """Whether this profile's source already carries forecast slots beyond known data."""
        source = self.source
        return bool(source and source.get("forecast_attributes"))

    # -- network profiles -------------------------------------------------------

    @property
    def calendar(self) -> dict[str, Any]:
        return self.document.get("calendar", {})

    @property
    def energy_bands(self) -> list[dict[str, Any]]:
        return self.document.get("energy_bands", [])

    @property
    def energy_bands_template(self) -> str | None:
        return self.document.get("energy_bands_template")

    @property
    def demand_charge(self) -> dict[str, Any]:
        return self.document.get("demand_charge", {})

    @property
    def demand_charges(self) -> list[dict[str, Any]]:
        return self.document.get("demand_charges", [])

    @property
    def capacity_limit(self) -> dict[str, Any]:
        return self.document.get("capacity_limit", {})

    @property
    def flat_demand_charge(self) -> Any:
        return self.document.get("flat_demand_charge")

    @property
    def advanced_keys(self) -> set[str]:
        """Options shown in the collapsed Advanced section."""
        return {key for key, option in self.options.items() if option.get("advanced")}

    def selector_schema(
        self, *, hass: HomeAssistant | None = None, skip: set[str] = frozenset()
    ) -> dict[Any, Any]:
        """Build a voluptuous schema fragment for this profile's options.

        ``skip`` omits options resolved elsewhere in the flow -- for example a
        "load/sensor" entity that a create-a-sensor flow builds dynamically
        rather than asking the user to pick directly. Pass ``hass`` for forms
        so config entries are presented in a standard dropdown.
        """
        basic: dict[Any, Any] = {}
        advanced: dict[Any, Any] = {}
        for key, option in self.options.items():
            if key in skip:
                continue
            schema = advanced if option.get("advanced") else basic
            marker = vol.Required if option.get("required", True) else vol.Optional
            if "default" in option:
                field_key = marker(key, default=option["default"])
            else:
                field_key = marker(key)
            field_selector = selector.selector(option["selector"])
            if hass is not None and isinstance(field_selector, selector.ConfigEntrySelector):
                # The HA frontend cannot initialize a config_entry field in a flow.
                entries = hass.config_entries.async_entries(
                    field_selector.config.get("integration")
                )
                field_selector = selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        options=[
                            selector.SelectOptionDict(value=entry.entry_id, label=entry.title)
                            for entry in entries
                        ],
                    )
                )
            elif (
                hass is not None
                and key == "area"
                and isinstance(field_selector, selector.TextSelector)
                and (areas := _nordpool_areas(hass))
            ):
                field_selector = selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        options=areas,
                        custom_value=True,
                    )
                )
            schema[field_key] = field_selector
        return with_advanced(basic, advanced)


def _nordpool_areas(hass: HomeAssistant) -> list[str]:
    """Price areas configured in the core Nord Pool entries, in a stable order."""
    areas: dict[str, None] = {}
    for entry in hass.config_entries.async_entries("nordpool"):
        configured = entry.data.get("areas")
        if isinstance(configured, list | tuple):
            areas.update((area, None) for area in configured if isinstance(area, str))
    return list(areas)


@dataclass(slots=True)
class ProfileLoadResult:
    """Outcome of scanning the profile directories."""

    profiles: dict[str, Profile] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    """Path -> human-readable reason. Surfaced as a repair, never swallowed."""


def validate_document(document: Any) -> dict[str, Any]:
    """Validate a raw parsed YAML document, raising ProfileError on failure."""
    if not isinstance(document, dict):
        raise ProfileError("profile must be a YAML mapping")
    try:
        return PROFILE_SCHEMA(document)
    except vol.Invalid as err:
        raise ProfileError(humanize_error(err)) from err


def humanize_error(err: vol.Invalid) -> str:
    """Render a voluptuous error in terms a profile author can act on."""
    path = "".join(f"[{part!r}]" for part in err.path)
    location = f" at {path}" if path else ""
    return f"{err.msg}{location}"
