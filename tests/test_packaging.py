"""Packaging and translation consistency.

A missing translation key does not raise -- it renders as a raw slug in the
user interface. These checks make that a test failure instead.
"""

from __future__ import annotations

import json
from pathlib import Path

from homeassistant.util.yaml import load_yaml
import pytest

COMPONENT = Path(__file__).parent.parent / "custom_components" / "emhass_companion"
REPO = Path(__file__).parent.parent


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def strings() -> dict:
    return _json(COMPONENT / "strings.json")


# --- manifest ----------------------------------------------------------------


def test_manifest_has_the_keys_hacs_and_hassfest_require():
    manifest = _json(COMPONENT / "manifest.json")
    for key in (
        "domain",
        "name",
        "codeowners",
        "documentation",
        "issue_tracker",
        "version",
        "iot_class",
        "integration_type",
        "config_flow",
    ):
        assert key in manifest, f"manifest.json is missing '{key}'"
    assert manifest["domain"] == COMPONENT.name


def test_manifest_keys_are_sorted():
    """hassfest requires domain, name, then strict alphabetical order.

    A hard error in CI, and invisible locally, so it is asserted here.
    """
    manifest = _json(COMPONENT / "manifest.json")
    keys = list(manifest)
    assert keys[:2] == ["domain", "name"], "domain and name must come first"
    assert keys[2:] == sorted(keys[2:]), f"remaining keys are not alphabetical: {keys[2:]}"


def test_subentry_translations_have_no_removed_title_key():
    """`title` was moved out of flow blocks; hassfest flags it as removed."""
    strings = _json(COMPONENT / "strings.json")
    for name, subentry in strings["config_subentries"].items():
        assert "title" not in subentry, f"config_subentries.{name} still has a title"
    assert "title" not in strings["config"]


def test_subentry_translations_have_the_required_keys():
    """hassfest requires entry_type and initiate_flow.user for subentry flows."""
    strings = _json(COMPONENT / "strings.json")
    for name, subentry in strings["config_subentries"].items():
        assert subentry.get("entry_type"), f"config_subentries.{name} has no entry_type"
        assert subentry.get("initiate_flow", {}).get("user"), (
            f"config_subentries.{name} has no initiate_flow.user"
        )


def test_data_descriptions_only_describe_existing_fields():
    """hassfest rejects a data_description key with no matching data key."""
    strings = _json(COMPONENT / "strings.json")
    blocks = [strings.get("config", {}), strings.get("options", {})]
    blocks += list(strings.get("config_subentries", {}).values())

    for block in blocks:
        for step_name, step in block.get("step", {}).items():
            described = set(step.get("data_description", {}))
            labelled = set(step.get("data", {}))
            assert described <= labelled, (
                f"step '{step_name}' describes fields it does not label: {described - labelled}"
            )
            for sec_name, sec in step.get("sections", {}).items():
                described = set(sec.get("data_description", {}))
                labelled = set(sec.get("data", {}))
                assert described <= labelled, (
                    f"step '{step_name}' section '{sec_name}' describes fields it does not "
                    f"label: {described - labelled}"
                )


@pytest.mark.parametrize(
    "filename",
    [
        "strings.json",
        "translations/en.json",
        "translations/sv.json",
        "translations/fr.json",
        "translations/nl.json",
    ],
)
def test_section_descriptions_are_single_line_plain_text(filename):
    """The frontend renders a section's description as plain text.

    Markdown shows up literally and newlines collapse to spaces, so anything
    formatted belongs in the step description or a field's data_description
    (both rendered as markdown), never in `sections.<key>.description`.
    """
    strings = _json(COMPONENT / filename)
    blocks = [strings.get("config", {}), strings.get("options", {})]
    blocks += list(strings.get("config_subentries", {}).values())
    for block in blocks:
        for step_name, step in block.get("step", {}).items():
            for sec_name, sec in step.get("sections", {}).items():
                text = sec.get("description", "")
                assert "\n" not in text, (filename, step_name, sec_name)
                assert not any(mark in text for mark in ("**", "`", "](")), (
                    filename,
                    step_name,
                    sec_name,
                )


@pytest.mark.parametrize(
    "filename",
    [
        "strings.json",
        "translations/en.json",
        "translations/sv.json",
        "translations/fr.json",
        "translations/nl.json",
    ],
)
@pytest.mark.parametrize(
    ("step", "blocks", "count"),
    [
        ("pv", ("config", "options"), 3),
        ("temperature", ("options",), 2),
    ],
)
def test_numbered_picker_explanations_match_the_numbered_sources(filename, step, blocks, count):
    """The Advanced picker labels its sources 1..n; the helper text under it
    must explain exactly those n, in the same order."""
    strings = _json(COMPONENT / filename)
    for block in blocks:
        helper = strings[block]["step"][step]["sections"]["advanced"]["data_description"]["profile"]
        lines = helper.split("\n")
        assert [line.split(". ", 1)[0] for line in lines] == [str(i) for i in range(1, count + 1)]


def test_imported_home_assistant_components_are_declared():
    """hassfest fails if a component is imported but not declared.

    Only visible in CI otherwise, and the failure names the component rather
    than the file, so it is worth catching here with the import in view.
    """
    import re

    manifest = _json(COMPONENT / "manifest.json")
    declared = set(manifest.get("dependencies", [])) | set(manifest.get("after_dependencies", []))
    # `hassio` is imported lazily inside a try/except, which the regex below
    # would otherwise miss.
    pattern = re.compile(r"from homeassistant\.components\.(\w+)")
    used: set[str] = set()
    for path in COMPONENT.rglob("*.py"):
        used |= set(pattern.findall(path.read_text(encoding="utf-8")))

    # Entity platforms are provided by the integration itself, not depended on.
    platforms = {
        "sensor",
        "binary_sensor",
        "switch",
        "select",
        "button",
        "number",
        "text",
        "time",
    }
    missing = used - declared - platforms
    assert not missing, f"imported but not declared in manifest.json: {missing}"


def test_hacs_manifest_is_valid():
    hacs = _json(REPO / "hacs.json")
    assert hacs["name"]
    # `persistent_directory` preserves a directory *inside* the integration
    # across updates. Using it for `profiles` would freeze the shipped
    # built-ins at whatever version was first installed. User profiles live in
    # <config>/emhass_companion/profiles/ instead, which HACS never touches.
    assert "persistent_directory" not in hacs


def test_english_translations_match_strings():
    """en.json is a copy of strings.json; drift means untranslated English."""
    assert _json(COMPONENT / "strings.json") == _json(COMPONENT / "translations" / "en.json")


# --- entity translation keys -------------------------------------------------

# (platform, translation_key) pairs declared in the entity modules.
EXPECTED_ENTITY_KEYS = {
    "sensor": {
        "pv_forecast",
        "load_forecast",
        "grid_forecast",
        "battery_power",
        "battery_soc",
        "buy_price",
        "sell_price",
        "optimization_status",
        "plan_cost",
        "last_payload",
        "solar_surplus",
        "solar_surplus_energy",
        "solar_surplus_start",
        "solar_surplus_end",
        # per deferrable load
        "scheduled_power",
        "next_start",
        "runtime_today",
        "battery_action",
        "surplus_budget",
    },
    "binary_sensor": {"plan_stale", "should_run", "running", "solar_surplus"},
    "switch": {
        "control_enabled",
        "load_enabled",
        "use_time_window",
        "semi_continuous",
        "single_constant",
        "load_requested",
        "start_asap",
    },
    "select": {"system_mode", "recurrence", "cost_fun"},
    "button": {"run_mpc", "run_now"},
    "number": {
        "nominal_power",
        "minimum_power",
        "operating_hours",
        "startup_penalty",
        "max_startups",
        "energy_needed",
        "surplus_headroom",
        "surplus_threshold",
    },
    "time": {"earliest_start", "latest_end"},
}


@pytest.mark.parametrize(
    ("platform", "keys"), EXPECTED_ENTITY_KEYS.items(), ids=EXPECTED_ENTITY_KEYS.keys()
)
def test_every_entity_has_a_translated_name(strings, platform, keys):
    translated = strings["entity"].get(platform, {})
    for key in keys:
        assert key in translated, f"strings.json has no entity.{platform}.{key}"
        assert translated[key].get("name"), f"entity.{platform}.{key} has no name"


def test_select_options_are_translated(strings):
    from custom_components.emhass_companion.const import COST_FUNS, RECURRENCES, SYSTEM_MODES

    for key, modes in (
        ("system_mode", SYSTEM_MODES),
        ("recurrence", RECURRENCES),
        ("cost_fun", COST_FUNS),
    ):
        states = strings["entity"]["select"][key]["state"]
        for mode in modes:
            assert mode in states, f"{key} option '{mode}' has no translation"


def _form_field_names(schema) -> set[str]:
    """Field names of a form, including those inside its Advanced section."""
    from custom_components.emhass_companion.const import ADVANCED_SECTION

    names: set[str] = set()
    for marker, value in schema.items():
        if str(marker) == ADVANCED_SECTION:
            names |= {str(inner.schema) for inner in value.schema.schema}
        else:
            names.add(str(marker.schema))
    return names


def _labelled_names(step: dict) -> set[str]:
    """Labelled fields of a translated step, including its Advanced section."""
    names = set(step.get("data", {}))
    for section in step.get("sections", {}).values():
        names |= set(section.get("data", {}))
    return names


def test_thermal_subentry_labels_cover_the_form_and_its_advanced_section(strings):
    from custom_components.emhass_companion.config_flow import (
        thermal_kind_schema,
        thermal_schema,
        water_tank_period_schema,
        water_tank_schema,
    )
    from custom_components.emhass_companion.const import SUBENTRY_TYPE_THERMAL

    steps = strings["config_subentries"][SUBENTRY_TYPE_THERMAL]["step"]
    forms = {
        "user": _form_field_names(thermal_kind_schema({})),
        "settings": _form_field_names(thermal_schema({})) - {"name"},
        "water_tank": _form_field_names(water_tank_schema({})),
        "water_tank_period": _form_field_names(water_tank_period_schema({})),
        "reconfigure": _form_field_names(thermal_schema({}, initial=False)),
        "reconfigure_water_tank": _form_field_names(water_tank_schema({}, initial=False)),
    }
    for step, fields in forms.items():
        assert fields == _labelled_names(steps[step]), step


def test_deferrable_subentry_is_translated(strings):
    """A subentry with no translations shows raw field names when adding a load."""
    from custom_components.emhass_companion.config_flow import (
        deferrable_kind_schema,
        deferrable_schema,
    )
    from custom_components.emhass_companion.const import RECURRENCES, SUBENTRY_TYPE_DEFERRABLE

    subentry = strings["config_subentries"][SUBENTRY_TYPE_DEFERRABLE]
    assert subentry["entry_type"]

    # Each step deliberately shows different fields: the first asks only what
    # decides the rest, and reconfigure offers only what the subentry still
    # owns, because everything else became an entity the moment the load was
    # created.
    for step, schema in (
        ("user", deferrable_kind_schema({})),
        ("reconfigure", deferrable_schema({}, initial=False)),
    ):
        fields = _form_field_names(schema)
        labelled = set(subentry["step"][step]["data"])
        assert fields <= labelled, f"{step} is missing labels for {fields - labelled}"
        assert labelled <= fields, f"{step} labels fields it does not show: {labelled - fields}"

    # The settings step shows a different subset per recurrence, so its one set
    # of labels has to cover every branch and label nothing that no branch shows.
    shown: set[str] = set()
    for recurrence in RECURRENCES:
        shown |= _form_field_names(deferrable_schema({}, recurrence=recurrence))
    labelled = _labelled_names(subentry["step"]["settings"])
    assert shown <= labelled, f"settings is missing labels for {shown - labelled}"
    assert labelled <= shown, f"settings labels fields no recurrence shows: {labelled - shown}"


def test_every_platform_is_forwarded(strings):
    """A platform module that is never forwarded creates no entities at all."""
    from custom_components.emhass_companion import PLATFORMS

    forwarded = {platform.value for platform in PLATFORMS}
    assert set(EXPECTED_ENTITY_KEYS) <= forwarded, (
        f"not forwarded: {set(EXPECTED_ENTITY_KEYS) - forwarded}"
    )


# --- services ----------------------------------------------------------------


def test_services_yaml_matches_registered_services(strings):
    from custom_components.emhass_companion.services import (
        SERVICE_CLEAR_BATTERY_RESERVE,
        SERVICE_EXPORT_SETTINGS,
        SERVICE_RUN_DAYAHEAD,
        SERVICE_RUN_MPC,
        SERVICE_SET_ADVANCED_OPTIONS,
        SERVICE_SET_BATTERY_RESERVE,
        SERVICE_SET_HOT_WATER_PLAN,
        SERVICE_SET_SNOW_COVER,
        SERVICE_TEST_PROFILE,
        SERVICE_TRAIN_LOAD_FORECASTER,
        SERVICE_TYPICAL_LOAD_FORECAST,
    )

    registered = {
        SERVICE_CLEAR_BATTERY_RESERVE,
        SERVICE_EXPORT_SETTINGS,
        SERVICE_RUN_DAYAHEAD,
        SERVICE_RUN_MPC,
        SERVICE_SET_ADVANCED_OPTIONS,
        SERVICE_SET_BATTERY_RESERVE,
        SERVICE_SET_HOT_WATER_PLAN,
        SERVICE_SET_SNOW_COVER,
        SERVICE_TEST_PROFILE,
        SERVICE_TRAIN_LOAD_FORECASTER,
        SERVICE_TYPICAL_LOAD_FORECAST,
    }
    declared = set(load_yaml(str(COMPONENT / "services.yaml")))
    described = set(strings["services"])

    assert declared == registered, "services.yaml does not match the registered services"
    assert described == registered, "strings.json does not describe every service"


# --- issues ------------------------------------------------------------------


def test_every_repair_issue_has_translations(strings):
    """Every ISSUE_* constant, not a hand-kept list -- an untranslated repair
    renders as a slug in the one place the user goes when something is wrong."""
    from custom_components.emhass_companion import const

    issues = [value for name, value in vars(const).items() if name.startswith("ISSUE_")]
    assert issues

    for issue in issues:
        assert issue in strings["issues"], f"issue '{issue}' has no translation"
        assert strings["issues"][issue].get("title")
        assert strings["issues"][issue].get("description")


# --- config flow -------------------------------------------------------------


def test_every_config_flow_error_is_translated(strings):
    """An untranslated error renders as a slug mid-setup."""
    for key in ("cannot_connect", "unknown_version", "version_too_old"):
        assert key in strings["config"]["error"]


def test_config_flow_steps_are_translated(strings):
    steps = strings["config"]["step"]
    for step in (
        "user",
        "price",
        "price_options",
        "buy_price",
        "sell_price",
        "price_forecast",
        "price_forecast_options",
        "pv",
        "pv_options",
        "load",
        "load_options",
        "battery",
        "inverter_settings",
        "grid",
    ):
        assert step in steps, f"config step '{step}' has no translation"
        assert steps[step].get("title"), f"config step '{step}' has no title"


def test_options_flow_menu_is_translated(strings):
    menu = strings["options"]["step"]["init"]["menu_options"]
    for option in ("battery", "inverter_settings", "grid", "tariff", "inverter"):
        assert option in menu
        assert option in strings["options"]["step"]


def test_price_pages_are_translated_in_both_flows(strings):
    for block in ("config", "options"):
        steps = strings[block]["step"]
        for step in (
            "price" if block == "config" else "tariff",
            "price_options",
            "buy_price",
            "sell_price",
            "price_forecast",
            "price_forecast_options",
        ):
            assert steps[step].get("title"), (block, step)


def test_battery_action_states_are_translated(strings):
    from custom_components.emhass_companion.const import BATTERY_ACTIONS

    states = strings["entity"]["sensor"]["battery_action"]["state"]
    for action in BATTERY_ACTIONS:
        assert action in states, f"battery action '{action}' has no translation"


def test_every_inverter_profile_defines_the_fallback_action(strings):
    """The executor falls back to self-consumption whenever a plan goes stale.

    A profile missing that action leaves the watchdog with nothing to do.
    """
    from homeassistant.util.yaml import load_yaml

    from custom_components.emhass_companion.const import MODE_SELF_CONSUME
    from custom_components.emhass_companion.profiles import BUILTIN_ROOT

    profiles = sorted((BUILTIN_ROOT / "inverter").glob("*.yaml"))
    assert profiles, "no built-in inverter profiles found"
    for path in profiles:
        actions = load_yaml(str(path))["actions"]
        assert MODE_SELF_CONSUME in actions, f"{path.name} has no self_consume action"


# --- dashboard cards ---------------------------------------------------------


# The cards used to ship as a single emhass-cards.js; split into a shared
# core module plus one bundle per card family so that a lost race against the
# frontend's own fixed element-registration timeout (home-assistant/frontend
# #52960) only takes down one family's elements instead of all fourteen.
CORE_FILE = "emhass-core.js"
CARD_FILES = (
    "emhass-plan-card.js",
    "emhass-deferrable-cards.js",
    "emhass-health-card.js",
    "emhass-status-card.js",
    "emhass-overview-card.js",
    "emhass-briefing-card.js",
    "emhass-horizon-card.js",
    "emhass-tariff-card.js",
    "emhass-economy-card.js",
    "emhass-tank-card.js",
    "emhass-reserve-card.js",
    "emhass-fleet-card.js",
)
FRONTEND_FILES = (CORE_FILE, *CARD_FILES)

# The ambient names the cards are allowed to reach for without declaring them:
# the standard library, plus the slice of the browser they actually use. Kept
# as an explicit list rather than a blanket exemption so that
# test_every_name_a_bundle_uses_is_declared_somewhere_in_it stays meaningful --
# a typo'd global is a card that throws at render time, same as any other
# undeclared name.
_GLOBALS = frozenset(
    """
    Array Boolean Date Error Infinity Intl JSON Map Math NaN Number Object
    Promise RegExp Set String Symbol TypeError WeakMap
    decodeURIComponent encodeURIComponent isFinite isNaN parseFloat parseInt
    undefined
    AbortController CustomEvent Element Event HTMLElement Node
    ResizeObserver URL URLSearchParams
    cancelAnimationFrame clearInterval clearTimeout console customElements
    document fetch getComputedStyle location navigator requestAnimationFrame
    setInterval setTimeout window
    """.split()  # noqa: SIM905 -- list literal would be a wall of quoted strings
)

# Every card across all bundles, which is also the list the picker must offer.
CARDS = (
    "emhass-plan-card",
    "emhass-deferrable-card",
    "emhass-deferrable-swipe-card",
    "emhass-deferrable-strip-card",
    "emhass-health-card",
    "emhass-status-card",
    "emhass-overview-card",
    "emhass-briefing-card",
    "emhass-horizon-card",
    "emhass-tariff-card",
    "emhass-economy-card",
    "emhass-tank-card",
    "emhass-reserve-card",
    "emhass-fleet-card",
)


@pytest.fixture(scope="module")
def bundle() -> str:
    """Every shipped frontend file concatenated into one string.

    Only good for substring/regex checks below -- each file is its own ES
    module with its own `import`/`export` statements, so the concatenation
    itself is not valid as a single module. `test_card_bundle_parses_as_a_javascript_module`
    parses each file separately for that reason.
    """
    parts = []
    for filename in FRONTEND_FILES:
        path = COMPONENT / "frontend" / filename
        assert path.is_file(), f"card bundle missing at {path}"
        parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


@pytest.mark.parametrize("filename", FRONTEND_FILES)
def test_card_bundle_parses_as_a_javascript_module(filename):
    """Syntax-check each card bundle without needing Node.

    Every file is plain ES2017-compatible JavaScript on purpose: it can then
    be parsed by a pure-Python parser, which is the only way these files get
    any automated checking at all. Optional chaining and nullish coalescing
    are deliberately avoided for the same reason. `__VERSION__` is the
    placeholder frontend.py substitutes with the real integration version at
    serve time; any string parses fine here.
    """
    esprima = pytest.importorskip("esprima")
    source = (COMPONENT / "frontend" / filename).read_text(encoding="utf-8")
    esprima.parseModule(source.replace("__VERSION__", "0.0.0"))


def test_card_bundle_avoids_syntax_the_parser_cannot_check(bundle):
    """Guard the constraint above, since a lapse silently disables the check."""
    assert "?." not in bundle, "optional chaining defeats the syntax check"
    assert "??" not in bundle, "nullish coalescing defeats the syntax check"


# The checks below exist because parsing is not enough. A `const` declared
# twice in one scope, a name imported that the core module does not export,
# and a name used that nothing declares are all *early errors*: a real engine
# rejects the whole module before running a line of it, but a parser accepts
# them happily. Splitting one file into six introduced all three at once --
# every card on the dashboard became a red "Configuration error" box while
# test_card_bundle_parses_as_a_javascript_module stayed green.


def _ast(filename):
    esprima = pytest.importorskip("esprima")
    source = (COMPONENT / "frontend" / filename).read_text(encoding="utf-8")
    return esprima.parseModule(source.replace("__VERSION__", "0.0.0"), {"loc": True})


def _nodes(node):
    """Every node beneath (and including) `node`, in no particular order."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, list):
            stack.extend(item for item in current if item is not None)
            continue
        if not hasattr(current, "type"):
            continue
        yield current
        for key, child in vars(current).items():
            if key not in ("loc", "range", "type") and (
                isinstance(child, list) or hasattr(child, "type")
            ):
                stack.append(child)


def _bound_names(pattern):
    """Every name a binding pattern introduces, destructuring included."""
    if pattern is None:
        return
    if pattern.type == "Identifier":
        yield pattern.name
    elif pattern.type == "ObjectPattern":
        for prop in pattern.properties:
            yield from _bound_names(prop.value if prop.type == "Property" else prop.argument)
    elif pattern.type == "ArrayPattern":
        for element in pattern.elements:
            yield from _bound_names(element)
    elif pattern.type == "AssignmentPattern":
        yield from _bound_names(pattern.left)
    elif pattern.type == "RestElement":
        yield from _bound_names(pattern.argument)


def test_the_core_module_exports_every_name_the_cards_import():
    """An import of a name core does not export kills the importing bundle.

    Not the statement -- the module: the browser refuses to instantiate it at
    all, so one missing `export` takes down every card in that family. The
    core module keeps its whole surface in one `export {...}` list precisely
    so this stays checkable, and a helper moved between files is exactly the
    edit that breaks it.
    """
    exported = {
        specifier.exported.name
        for node in _ast(CORE_FILE).body
        if node.type == "ExportNamedDeclaration"
        for specifier in node.specifiers
    }
    assert exported, "the core module exports nothing at all"

    for filename in CARD_FILES:
        imported = {
            specifier.imported.name
            for node in _ast(filename).body
            if node.type == "ImportDeclaration"
            for specifier in node.specifiers
            if specifier.type == "ImportSpecifier"
        }
        missing = imported - exported
        assert not missing, f"{filename} imports {sorted(missing)}, which {CORE_FILE} lacks"


@pytest.mark.parametrize("filename", FRONTEND_FILES)
def test_no_binding_is_declared_twice_in_one_function_body(filename):
    """A `let`/`const` redeclaration is a SyntaxError for the whole file.

    Checked per function body rather than per scope, which is the case a file
    split actually produces: two halves of what were separate methods land in
    one, and the second `const` of a name is fatal even though both halves
    were fine where they came from.
    """
    ast = _ast(filename)
    bodies = [ast.body]
    bodies += [
        node.body.body
        for node in _nodes(ast)
        if node.type in ("FunctionDeclaration", "FunctionExpression", "ArrowFunctionExpression")
        and node.body.type == "BlockStatement"
    ]

    for statements in bodies:
        seen = {}
        for statement in statements:
            if statement.type == "VariableDeclaration" and statement.kind in ("let", "const"):
                declared = [
                    (name, declarator.id)
                    for declarator in statement.declarations
                    for name in _bound_names(declarator.id)
                ]
            elif statement.type == "ClassDeclaration" and statement.id:
                declared = [(statement.id.name, statement.id)]
            else:
                continue
            for name, node in declared:
                first = seen.get(name)
                assert first is None, (
                    f"{filename}: '{name}' is declared twice in one scope, "
                    f"at lines {first} and {node.loc.start.line}"
                )
                seen[name] = node.loc.start.line


@pytest.mark.parametrize("filename", FRONTEND_FILES)
def test_every_name_a_bundle_uses_is_declared_somewhere_in_it(filename):
    """A name left behind by a file split throws the moment the card renders.

    Deliberately loose: every binding anywhere in the file counts, whatever
    its scope, so this never objects to shadowing or to a name used before its
    block. What it does catch is the name that is declared in *no* scope of
    this file and imported from nowhere -- which no amount of parsing will.
    """
    ast = _ast(filename)
    nodes = list(_nodes(ast))

    declared = set(_GLOBALS)
    for node in nodes:
        if node.type == "VariableDeclarator":
            declared.update(_bound_names(node.id))
        elif node.type == "ClassDeclaration" and node.id:
            declared.add(node.id.name)
        elif node.type in (
            "FunctionDeclaration",
            "FunctionExpression",
            "ArrowFunctionExpression",
        ):
            if getattr(node, "id", None):
                declared.add(node.id.name)
            for param in node.params:
                declared.update(_bound_names(param))
        elif node.type == "CatchClause":
            declared.update(_bound_names(node.param))
        elif node.type in ("ImportSpecifier", "ImportDefaultSpecifier", "ImportNamespaceSpecifier"):
            declared.add(node.local.name)

    # Everything an Identifier node can be that is not a reference to a
    # binding: a property name, a key, a label. Collected by walking the
    # parents that introduce them rather than by guessing at the name.
    non_references = set()
    for node in nodes:
        if node.type == "MemberExpression" and not node.computed:
            non_references.add(id(node.property))
        elif node.type in ("Property", "MethodDefinition") and not node.computed:
            non_references.add(id(node.key))
        elif node.type == "ImportSpecifier":
            non_references.add(id(node.imported))
            non_references.add(id(node.local))
        elif node.type == "ExportSpecifier":
            # `local` is left in: `export { x }` naming an undeclared x is the
            # mirror image of the bug this whole block is here for.
            non_references.add(id(node.exported))
        elif node.type in ("LabeledStatement", "BreakStatement", "ContinueStatement"):
            if getattr(node, "label", None):
                non_references.add(id(node.label))
        elif node.type in (
            "FunctionDeclaration",
            "FunctionExpression",
            "ClassDeclaration",
        ) and getattr(node, "id", None):
            non_references.add(id(node.id))

    unresolved = {
        node.name: node.loc.start.line
        for node in nodes
        if node.type == "Identifier"
        and id(node) not in non_references
        and node.name not in declared
    }
    assert not unresolved, f"{filename} uses undeclared names: {unresolved}"


def test_cards_are_registered_with_the_picker(bundle):
    """Without window.customCards a card never appears in the UI picker.

    An unregistered card can only be added by hand-writing YAML, which is
    exactly what shipping cards with the integration exists to avoid.
    """
    assert "window.customCards" in bundle
    for card in CARDS:
        assert f'customElements.define("{card}"' in bundle
        assert f'type: "{card}"' in bundle


def test_no_card_still_advertises_itself_as_experimental(bundle):
    """The lab bundle graduated into this one; the labels came with it."""
    assert "lab)" not in bundle, "a card is still named as an experiment"
    assert "lab:" not in bundle, "a card is still named as an experiment"


def test_cards_look_up_hub_entities_by_their_real_translation_keys(bundle):
    """A key no entity publishes finds nothing, quietly.

    The later cards read a good deal more of the integration than the first two
    did -- decisions, stage timings, surplus windows -- so a typo here surfaces
    as one empty field rather than an empty card.
    """
    import re

    strings = _json(COMPONENT / "strings.json")
    entity = strings.get("entity", {})
    published = {f"{domain}.{key}" for domain in entity for key in entity.get(domain, {})}
    load_keys = {key.split(".", 1)[1] for key in published}

    # Hub entities are looked up domain-qualified, since two of them share a
    # translation key across domains.
    for key in re.findall(r'hub\["([a-z_]+\.[a-z_]+)"\]', bundle):
        assert key in published, f'a card asks the hub for "{key}", which nothing publishes'
    for key in re.findall(r'_entity\("([a-z_]+)"\)', bundle):
        assert key in load_keys, f'a card asks a load for "{key}", which nothing publishes'
    # An info box names its entity in a table rather than at the lookup, so the
    # same typo would slip past the patterns above.
    for key in re.findall(r'entity: "([a-z_]+\.[a-z_]+)"', bundle):
        assert key in published, f'an info box is pointed at "{key}", which nothing publishes'
    for key in re.findall(r'entity: "([a-z_]+)",', bundle):
        assert key in load_keys, f'a load info box is pointed at "{key}", which nothing publishes'


def test_every_card_editor_is_reachable_from_the_card_it_edits(bundle):
    """A defined editor element nothing returns is an editor nobody can open.

    getConfigElement is the only route the Lovelace dialog takes: without it
    the card falls back to the YAML box, which is exactly what these editors
    exist to avoid.
    """
    for card in CARDS:
        assert f'customElements.define("{card}-editor"' in bundle, f"{card} has no editor"
        assert f'document.createElement("{card}-editor")' in bundle, (
            f"{card} never returns its editor"
        )


@pytest.mark.parametrize(
    ("table", "order", "defaults"),
    [
        ("HEALTH_METRICS", "HEALTH_METRIC_ORDER", "HEALTH_DEFAULTS"),
        ("TILE_METRICS", "TILE_ORDER", "TILE_DEFAULTS"),
        ("LOAD_METRICS", "LOAD_METRIC_ORDER", "LOAD_BOX_DEFAULTS"),
    ],
)
def test_selectable_boxes_only_offer_metrics_that_exist(bundle, table, order, defaults):
    """A dropdown option with no entry behind it renders an undefined label.

    And a default naming a metric that does not exist is worse: the box is not
    chosen by anyone, so it is the *shipped* layout that breaks.
    """
    import re

    body = bundle.split(f"const {table} = {{", 1)[1].split("\n};", 1)[0]
    defined = set(re.findall(r"^  ([a-z_]+): \{", body, re.MULTILINE))
    offered = set(
        re.findall(r'"([a-z_]+)"', bundle.split(f"const {order} = [", 1)[1].split("];", 1)[0])
    )
    assert offered == defined, f"{order} and {table} disagree: {offered ^ defined}"

    written = bundle.split(f"const {defaults} = [", 1)[1].split("];", 1)[0]
    for key in re.findall(r'"([a-z_]+)"', written):
        assert key in defined, f'{defaults} names "{key}", which is not a metric'


# --- additional translations -------------------------------------------------


def _leaf_paths(node, prefix=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _leaf_paths(value, f"{prefix}.{key}")
    elif isinstance(node, str):
        yield prefix


@pytest.mark.parametrize(
    "language",
    [path.stem for path in sorted((COMPONENT / "translations").glob("*.json"))],
)
def test_translation_has_the_same_keys_as_strings(language):
    """A translation with extra or missing keys is rejected by hassfest.

    Missing keys also fall back to English silently, so a partial translation
    is easy to ship without noticing.
    """
    strings = _json(COMPONENT / "strings.json")
    translated = _json(COMPONENT / "translations" / f"{language}.json")

    expected = set(_leaf_paths(strings))
    actual = set(_leaf_paths(translated))

    assert not expected - actual, f"{language}.json is missing: {expected - actual}"
    assert not actual - expected, f"{language}.json has extra keys: {actual - expected}"


def test_translations_keep_their_placeholders():
    """A dropped placeholder renders as a literal brace to the user."""
    import re

    strings = _json(COMPONENT / "strings.json")

    def leaves(node, prefix=""):
        if isinstance(node, dict):
            for key, value in node.items():
                yield from leaves(value, f"{prefix}.{key}")
        elif isinstance(node, str):
            yield prefix, node

    english = dict(leaves(strings))
    pattern = re.compile(r"\{(\w+)\}")

    for path in sorted((COMPONENT / "translations").glob("*.json")):
        translated = dict(leaves(_json(path)))
        for key, value in english.items():
            expected = set(pattern.findall(value))
            actual = set(pattern.findall(translated.get(key, "")))
            assert expected == actual, f"{path.name}{key}: placeholders {expected} became {actual}"


def test_translations_have_no_unescaped_icu_braces():
    """Unescaped non-placeholder braces (like `{{ spot }}`) break HA's ICU parser."""
    import re

    def leaves(node, prefix=""):
        if isinstance(node, dict):
            for key, value in node.items():
                yield from leaves(value, f"{prefix}.{key}")
        elif isinstance(node, str):
            yield prefix, node

    # Strip ICU single-quoted brace escapes (e.g. `'{{ spot - 0.05 }}'`) and
    # valid `{placeholder}` arguments; any remaining `{` or `}` will trigger
    # `Translation error: MALFORMED_ARGUMENT` in Home Assistant's frontend.
    icu_quoted = re.compile(r"'[^']*[{}][^']*'")
    placeholder = re.compile(r"\{[a-zA-Z0-9_]+\}")

    files = [
        COMPONENT / "strings.json",
        *sorted((COMPONENT / "translations").glob("*.json")),
    ]
    for path in files:
        for key, value in leaves(_json(path)):
            cleaned = placeholder.sub("", icu_quoted.sub("", value))
            assert "{" not in cleaned and "}" not in cleaned, (
                f"{path.name}{key} has unescaped ICU braces: {value!r}"
            )


# --- brand icon ---------------------------------------------------------------

# Since Home Assistant 2026.3.0, a custom integration ships its own icon
# directly rather than depending on a PR being merged into the separate
# home-assistant/brands repository: https://developers.home-assistant.io/blog/2026/02/24/brands-proxy-api/
BRAND_SPEC = {
    "icon.png": (256, 256),
    "icon@2x.png": (512, 512),
}
BRAND_LOGO_SHORTEST_SIDE = {
    "logo.png": 256,
    "logo@2x.png": 512,
}


@pytest.mark.parametrize(("filename", "size"), BRAND_SPEC.items())
def test_brand_icon_matches_the_required_square_size(filename, size):
    """The proxy serves whatever is on disk verbatim -- a wrong size ships as-is."""
    from PIL import Image

    path = COMPONENT / "brand" / filename
    assert path.is_file(), f"missing {path}"
    with Image.open(path) as img:
        assert img.size == size, f"{filename} is {img.size}, expected {size}"
        assert img.mode == "RGBA", f"{filename} has no alpha channel"


@pytest.mark.parametrize(("filename", "shortest_side"), BRAND_LOGO_SHORTEST_SIDE.items())
def test_brand_logo_is_landscape_with_the_right_height(filename, shortest_side):
    from PIL import Image

    path = COMPONENT / "brand" / filename
    assert path.is_file(), f"missing {path}"
    with Image.open(path) as img:
        width, height = img.size
        assert height == shortest_side, f"{filename} height is {height}, expected {shortest_side}"
        assert width >= height, f"{filename} is not landscape: {img.size}"


def test_brand_icon_has_a_transparent_background():
    """Guidelines: "images with transparency are preferred"."""
    from PIL import Image

    with Image.open(COMPONENT / "brand" / "icon.png") as img:
        assert img.getpixel((0, 0))[3] == 0, "top-left corner is not transparent"


def test_cards_match_entities_by_translation_key(bundle):
    """Entity ids are translated and renameable; unique_id never reaches the card.

    Both cards used to locate a load's entities by English substrings of the
    entity id (`id.includes("should_run")`). An entity id is built from the
    entity's translated name, so on a Swedish install -- a translation this
    repo ships itself -- `should_run` is `binary_sensor.<load>_ska_kora` and
    the match found nothing at all, leaving every per-load card empty. A
    rename broke it the same way.

    Keying on unique_id instead looked like the fix and was worse: it failed
    on *every* install, in every language. `hass.entities` is the registry's
    display collection (`config/entity_registry/list_for_display`), whose
    entries carry `ei`/`di`/`pl`/`tk` and a few display fields -- and no
    unique_id whatsoever. Both cards silently found zero entities, so the plan
    card read "No plan yet" and every deferrable card read "No deferrable
    load". translation_key is the only identifier that is stable across
    renames and languages *and* actually delivered to the frontend.
    """
    source = bundle
    assert "id.includes(" not in source, "entity ids are not a stable key"
    # Reading it, not the prose above explaining why nothing may.
    assert ".unique_id" not in source, "unique_id is not in the display registry"
    assert '["unique_id"]' not in source, "unique_id is not in the display registry"
    assert "entry.translation_key" in source
    assert '"should_run" in load.entities' in source


def test_cards_look_up_load_entities_by_their_real_translation_keys(bundle):
    """A load's key is what strings.json calls it, not what Python calls it.

    Two of a load's entities are namespaced away from the hub's in
    strings.json: `key="enabled"` is `translation_key="load_enabled"`, and
    `key="requested"` is `translation_key="load_requested"`. Since the cards
    now key on translation_key, asking for "enabled" or "requested" finds
    nothing -- which loses the whole controls row of every deferrable card.
    """
    import re

    source = bundle

    # Every translation key the cards ask a load for must be one a load
    # actually publishes, per strings.json.
    strings = _json(COMPONENT / "strings.json")
    published = {
        key
        for domain in ("binary_sensor", "button", "number", "select", "sensor", "switch", "time")
        for key in strings.get("entity", {}).get(domain, {})
    }
    assert {"load_enabled", "load_requested"} <= published, "strings.json changed shape"

    for key in re.findall(r'find\("([a-z_]+)"\)', source):
        assert key in published, f'the card asks a load for "{key}", which no entity publishes'
    for match in re.findall(r"wanted = \[([^\]]+)\]", source):
        for key in re.findall(r'"([a-z_]+)"', match):
            assert key in published, f'the card asks a load for "{key}", which no entity publishes'


def test_cards_attach_their_shadow_root_at_most_once(bundle):
    """`setConfig` runs repeatedly on one element, `attachShadow` may not.

    The card editor calls `setConfig` on the same element for every option
    the user changes, and `setConfig` clears `_root` so the markup is rebuilt.
    An unguarded `attachShadow` in that rebuild throws `NotSupportedError`,
    which red-cards the element the moment anyone edits the card.
    """
    source = bundle
    assert source.count("this.attachShadow(") == source.count(
        "if (!this.shadowRoot) this.attachShadow("
    )


@pytest.mark.parametrize(
    "filename",
    [
        "strings.json",
        "translations/en.json",
        "translations/sv.json",
        "translations/fr.json",
        "translations/nl.json",
    ],
)
@pytest.mark.parametrize("step", ["grid", "battery", "inverter_settings"])
def test_sectioned_form_fields_are_labelled_where_the_schema_puts_them(filename, step):
    from custom_components.emhass_companion.config_flow import (
        battery_schema,
        grid_schema,
        inverter_schema,
    )
    from custom_components.emhass_companion.const import ADVANCED_SECTION

    schema = {
        "grid": grid_schema,
        "battery": battery_schema,
        "inverter_settings": inverter_schema,
    }[step]({})
    basic = {str(k) for k in schema if str(k) != ADVANCED_SECTION}
    inner = next(v for k, v in schema.items() if str(k) == ADVANCED_SECTION).schema.schema
    advanced = {str(k) for k in inner}
    strings = _json(COMPONENT / filename)
    for block in ("config", "options"):
        form = strings[block]["step"][step]
        assert basic <= set(form["data"]), (filename, block)
        section = form["sections"][ADVANCED_SECTION]
        assert section["name"] and advanced <= set(section["data"]), (filename, block)


def test_every_inverter_profile_option_has_a_label():
    """Profile options are labelled by step-level keys, not by the profile's own name."""
    options: dict[str, bool] = {}
    for path in sorted((COMPONENT / "profiles" / "builtin" / "inverter").glob("*.yaml")):
        for key, option in (load_yaml(str(path)).get("options") or {}).items():
            options[key] = bool(option.get("advanced"))
    for name in (
        "strings.json",
        "translations/en.json",
        "translations/sv.json",
        "translations/fr.json",
        "translations/nl.json",
    ):
        document = _json(COMPONENT / name)
        for flow in ("config", "options"):
            step = document[flow]["step"]["inverter_options"]
            basic, advanced = step["data"], step["sections"]["advanced"]["data"]
            for key, is_advanced in options.items():
                assert key in (advanced if is_advanced else basic), (name, flow, key)
        sub_step = document["config_subentries"]["primary_inverter"]["step"]["inverter_options"]
        sub_basic, sub_advanced = sub_step["data"], sub_step["sections"]["advanced"]["data"]
        for key, is_advanced in options.items():
            assert key in (sub_advanced if is_advanced else sub_basic), (
                name,
                "config_subentries.primary_inverter",
                key,
            )
