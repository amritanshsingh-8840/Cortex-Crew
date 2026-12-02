"""LabServe dashboard (Streamlit UI) — user-input-first.

Run it with:
    streamlit run app.py

First take ALL data from the user (budget, parts, operators, bays,
optional suppliers, optional recipe), show a summary, then run the
REAL planner (labserve.planner.run_request) on that data. The rules
stay inside the tools — this UI never bypasses them. If an order is
over Rs 2000, the run pauses and waits for a human to click Approve;
only then does it resume from the checkpoint (labserve.planner.resume).
"""

import copy
import json
import os
import tempfile

import streamlit as st

from labserve.interactive import load_foundry_json
from labserve.parser import parse_request_general
from labserve.planner import _singular_slug, resume, run_request
from labserve.state import (APPROVAL_LIMIT, PRODUCT_NAMES, RECIPES, RULEBOOK,
                            build_state, slugify)
from labserve.tools import release_bay

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FOUNDRY_JSON = os.path.join(BASE_DIR, "foundry.json")
CHECKPOINT_PATH = os.path.join(
    tempfile.gettempdir(), "labserve-dashboard-checkpoint.json")


# ----------------------------------------------------------------------
# Data helpers: foundry.json dict <-> editor rows
# ----------------------------------------------------------------------

def load_default_data():
    """Load foundry.json (validated). Falls back to a minimal example."""
    try:
        return load_foundry_json(FOUNDRY_JSON)
    except Exception:
        return {
            "budget": 50000,
            "parts": [{"name": "Servo Motor", "qty": 12,
                       "unit_cost": 450, "min_clearance": 1}],
            "operators": [{"name": "Aarav", "clearance": 2}],
            "bays": [{"name": "Bay 1", "status": "free"}],
            "request": "I need 5 synthetic arms in Bay 2 by tomorrow",
            "operator": "Aarav",
        }


def _int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def parts_rows(data):
    return [{"name": p.get("name", ""), "qty": _int(p.get("qty")),
             "unit_cost": _int(p.get("unit_cost")),
             "min_clearance": _int(p.get("min_clearance"), 1)}
            for p in data.get("parts", [])]


def operator_rows(data):
    return [{"name": o.get("name", ""), "clearance": _int(o.get("clearance"), 1)}
            for o in data.get("operators", [])]


def bay_rows(data):
    return [{"name": b.get("name", ""),
             "status": str(b.get("status", "free")).lower()}
            for b in data.get("bays", [])]


def supplier_rows(data):
    """Flat rows for the suppliers editor: one row per supplier offer."""
    rows = []
    given = data.get("suppliers") or {}
    for part in data.get("parts", []):
        key = slugify(part.get("name", ""))
        for offer in given.get(key, []):
            rows.append({"part": part.get("name", ""),
                         "supplier": offer.get("supplier", ""),
                         "unit_cost": _int(offer.get("unit_cost")),
                         "days": _int(offer.get("days"), 2)})
    return rows


def recipe_rows(data):
    recipe = data.get("recipe") or {}
    names = {slugify(p.get("name", "")): p.get("name", "")
             for p in data.get("parts", [])}
    rows = []
    for key, qty in (recipe.get("parts_per_unit") or {}).items():
        rows.append({"part": names.get(slugify(key), key),
                     "qty_per_unit": _int(qty, 1)})
    return rows


def rows_to_data(budget, parts, operators, bays, suppliers,
                 recipe_product, recipe, request, operator):
    """Build a foundry data dict (foundry.json format) from editor rows."""
    data = {
        "budget": _int(budget),
        "parts": [{"name": str(r["name"]).strip(), "qty": _int(r.get("qty")),
                   "unit_cost": _int(r.get("unit_cost")),
                   "min_clearance": _int(r.get("min_clearance"), 1)}
                  for r in parts if str(r.get("name", "")).strip()],
        "operators": [{"name": str(r["name"]).strip(),
                       "clearance": _int(r.get("clearance"), 1)}
                      for r in operators if str(r.get("name", "")).strip()],
        "bays": [{"name": str(r["name"]).strip(),
                  "status": str(r.get("status", "free")).lower()
                  if str(r.get("status", "free")).lower() in ("free", "busy")
                  else "free"}
                 for r in bays if str(r.get("name", "")).strip()],
        "request": request,
        "operator": operator,
    }
    supplier_map = {}
    for r in suppliers:
        part_name = str(r.get("part", "")).strip()
        supplier = str(r.get("supplier", "")).strip()
        if not part_name or not supplier:
            continue
        supplier_map.setdefault(slugify(part_name), []).append(
            {"supplier": supplier, "unit_cost": _int(r.get("unit_cost")),
             "days": _int(r.get("days"), 2)})
    if supplier_map:
        data["suppliers"] = supplier_map
    parts_per_unit = {slugify(str(r["part"]).strip()): _int(r.get("qty_per_unit"), 1)
                      for r in recipe if str(r.get("part", "")).strip()}
    if recipe_product.strip() and parts_per_unit:
        data["recipe"] = {"product": recipe_product.strip(),
                          "parts_per_unit": parts_per_unit}
    return data


def do_run(data, request, operator, checkpoint_path, foundry=None,
           recipe_overrides=None):
    """Run the real planner on user data (same flow as interactive mode).

    The recipe from the editor is only passed as "the recipe for this
    request" when its product name matches the requested product
    (singular/plural safe). foundry.json ships with a synthetic-arm
    recipe prefilled — passing that for every request made the UI
    work only for synthetic arms. The recipe still reaches the
    planner through build_state(), keyed by its own product name.

    foundry (optional): a live foundry state saved from a previous
    run. When given, the run CONTINUES from that state — bays booked
    earlier stay booked, stock already borrowed stays borrowed, and
    the budget left carries over — instead of starting fresh. This
    is what makes a second request see "Bay 2 is booked" and replan
    to another bay (or refuse honestly when every bay is busy).
    """
    if foundry is None:
        foundry = build_state(data)
    else:
        foundry = copy.deepcopy(foundry)
    # Recipes edited in the Recipes section (product dropdown +
    # quantity dropdowns) override the built-in recipes. They are
    # merged into the foundry keyed by product slug, so the planner
    # uses them for that product on this and later runs.
    for _slug, _parts in (recipe_overrides or {}).items():
        foundry.setdefault("recipes", {})[slugify(_slug)] = {
            slugify(k): int(v) for k, v in _parts.items()}
    recipe = None
    if data.get("recipe"):
        known_parts = [inv["name"] for inv in foundry["inventory"].values()]
        parsed = parse_request_general(
            request, known_parts=known_parts,
            known_bays=list(foundry["bays"].keys()))
        recipe_product = (data["recipe"].get("product") or "")
        wanted = {_singular_slug(parsed.get("product", "")),
                  _singular_slug(parsed.get("product_key", ""))}
        if _singular_slug(recipe_product) in wanted:
            recipe = {slugify(k): int(v)
                      for k, v in (data["recipe"].get("parts_per_unit") or {}).items()}
            # Also store it in the live foundry, keyed by product, so
            # later requests for the same product keep working.
            foundry.setdefault("recipes", {})[slugify(recipe_product)] = recipe
    return run_request(request, operator, foundry, checkpoint_path, recipe=recipe)


def data_snapshot(data):
    """Snapshot of the STARTING data (budget/parts/operators/bays/
    suppliers) — used to tell whether the editor data changed since
    the live foundry was built. Request, operator and recipe are
    per-run inputs, so they are not part of the snapshot: changing
    only the request must continue the live foundry, not reset it."""
    keys = ("budget", "parts", "operators", "bays", "suppliers")
    return json.dumps({k: data.get(k) for k in keys},
                      sort_keys=True, default=str)


def booked_bay(result):
    """Which bay a finished run booked, if any (for the history list)."""
    for step in result.get("steps") or []:
        if step.get("tool") == "book_bay" and step.get("done"):
            return (step.get("args") or {}).get("bay", "")
    return ""


# ----------------------------------------------------------------------
# Page
# ----------------------------------------------------------------------

st.set_page_config(page_title="LabServe — Synthetic Fabrication Planner",
                   layout="wide")
st.title("LabServe — Synthetic Fabrication Planner")
st.caption("Autonomous planner for the 2049 Foundry (MCP + LangGraph). "
           "Enter your data first, then run the plan. "
           "The rules live inside the tools — this UI cannot bypass them.")
st.caption("UI version: English UI + request dropdowns + live status "
           "(parts left, budget left, bays, operators) + recipe editor "
           "with dropdowns (1 Dec). If you do not see these, you are "
           "running an old copy — delete the old labserve-starter folder "
           "and extract the latest zip again.")

if "data" not in st.session_state:
    st.session_state["data"] = load_default_data()
    st.session_state["editor_version"] = 0
    st.session_state["result"] = None
    st.session_state["approval_note"] = ""
    # Live foundry state saved across runs (booked bays, stock left,
    # budget left). None until the first Run builds it.
    st.session_state["foundry"] = None
    st.session_state["foundry_snapshot"] = None
    st.session_state["history"] = []
    # Recipe edits made in the Recipes section:
    # {product_slug: {part_slug: qty_per_unit}}
    st.session_state["recipe_overrides"] = {}

data = st.session_state["data"]
version = st.session_state["editor_version"]

# --- Section 1: Foundry data -------------------------------------------
st.header("1. Foundry data")

if st.button("Load foundry.json"):
    st.session_state["data"] = load_default_data()
    st.session_state["editor_version"] += 1
    st.session_state["result"] = None
    st.session_state["approval_note"] = ""
    st.session_state["foundry"] = None
    st.session_state["foundry_snapshot"] = None
    st.session_state["history"] = []
    st.session_state["recipe_overrides"] = {}
    st.session_state["budget"] = _int(st.session_state["data"].get("budget"), 50000)
    st.session_state["request_text"] = st.session_state["data"].get("request", "")
    st.rerun()

budget = st.number_input("Budget (Rs)", min_value=0, step=1000,
                         value=_int(data.get("budget"), 50000), key="budget")

st.subheader("Parts")
parts = st.data_editor(
    parts_rows(data), num_rows="dynamic", key=f"parts_editor_{version}",
    column_config={
        "name": st.column_config.TextColumn("Part name"),
        "qty": st.column_config.NumberColumn("Qty available", min_value=0, step=1),
        "unit_cost": st.column_config.NumberColumn("Unit price (Rs)", min_value=0, step=1),
        "min_clearance": st.column_config.NumberColumn("Min clearance (1-3)", min_value=1, max_value=3, step=1),
    })

st.subheader("Operators")
operators = st.data_editor(
    operator_rows(data), num_rows="dynamic", key=f"operators_editor_{version}",
    column_config={
        "name": st.column_config.TextColumn("Operator name"),
        "clearance": st.column_config.NumberColumn("Clearance (1-3)", min_value=1, max_value=3, step=1),
    })

st.subheader("Bays")
st.caption("This table is the STARTING data. After a Run books a bay, the "
           "real BUSY/FREE status is shown in \"Current status\" below "
           "and under the bay dropdown in section 2 — this table does not "
           "change on its own.")
bays = st.data_editor(
    bay_rows(data), num_rows="dynamic", key=f"bays_editor_{version}",
    column_config={
        "name": st.column_config.TextColumn("Bay name"),
        "status": st.column_config.SelectboxColumn("Status", options=["free", "busy"]),
    })

with st.expander("Suppliers (optional — leave empty to use defaults)"):
    st.caption("Defaults if empty: Standard = unit price, "
               "Budget ≈ 15% cheaper and slower, Express ≈ 25% costlier and faster.")
    suppliers = st.data_editor(
        supplier_rows(data), num_rows="dynamic", key=f"suppliers_editor_{version}",
        column_config={
            "part": st.column_config.TextColumn("Part name"),
            "supplier": st.column_config.TextColumn("Supplier"),
            "unit_cost": st.column_config.NumberColumn("Unit price (Rs)", min_value=0, step=1),
            "days": st.column_config.NumberColumn("Delivery days", min_value=0, step=1),
        })

with st.expander("Recipes — parts needed for one unit (edit with dropdowns)"):
    _overrides = st.session_state.get("recipe_overrides") or {}
    _effective_recipes = {**RECIPES, **_overrides}
    _part_display = {slugify(str(r.get("name", "")).strip()):
                     str(r.get("name", "")).strip()
                     for r in parts if str(r.get("name", "")).strip()}
    st.write("**Current recipes — parts needed for ONE unit:**")
    st.table([{
        "product": PRODUCT_NAMES.get(key, key.replace("_", " ").title()),
        "parts for one unit": ", ".join(
            f"{qty} x {_part_display.get(part, part)}"
            for part, qty in recipe_parts.items()) or "(none)",
        "edited": "yes" if key in _overrides else "",
    } for key, recipe_parts in _effective_recipes.items()])
    st.caption("A product that is itself a part (e.g. \"4 servo motors\") "
               "needs no recipe. To change a recipe, pick the product "
               "below, set each part's quantity per unit with the "
               "dropdowns (0 = not needed), then press Save recipe. "
               "The saved recipe is used by the next Run.")

    _recipe_part_names = list(_part_display.values())
    _recipe_options = list(PRODUCT_NAMES.values()) + ["Custom product"]
    _recipe_sel = st.selectbox("Product", _recipe_options,
                               key="recipe_sel_product")
    if _recipe_sel == "Custom product":
        _recipe_name = st.text_input("Custom product name",
                                     key="recipe_custom_name").strip()
    else:
        _recipe_name = _recipe_sel
    _recipe_slug = slugify(_recipe_name) if _recipe_name else ""
    _current_recipe = _effective_recipes.get(_recipe_slug, {})
    _qty_choices = {}
    if _recipe_slug:
        st.write(f"**Quantity per unit for {_recipe_name}:**")
        for _pname in _recipe_part_names:
            _pslug = slugify(_pname)
            _cur = min(_int(_current_recipe.get(_pslug), 0), 10)
            _qty_choices[_pslug] = st.selectbox(
                f"{_pname} — qty per unit", list(range(0, 11)),
                index=_cur, key=f"recipe_qty_{_recipe_slug}_{_pslug}")
        if st.button(f"Save recipe for {_recipe_name}"):
            _new_recipe = {p: q for p, q in _qty_choices.items() if q > 0}
            if _new_recipe:
                _overrides[_recipe_slug] = _new_recipe
                st.session_state["recipe_overrides"] = _overrides
                st.success(f"Recipe saved for {_recipe_name}: "
                           + ", ".join(f"{q} x {_part_display.get(p, p)}"
                                       for p, q in _new_recipe.items()))
            else:
                st.warning("Every quantity is 0 — set at least one part "
                           "to 1 or more, then save.")
            st.rerun()
    # Kept for the Run handler below (the old text editor is gone;
    # saved recipes now travel through recipe_overrides).
    recipe_product = ""
    recipe = []

# --- Data summary -------------------------------------------------------
part_names = [str(r.get("name", "")).strip() for r in parts
              if str(r.get("name", "")).strip()]
operator_names = [str(r.get("name", "")).strip() for r in operators
                  if str(r.get("name", "")).strip()]
bay_names = [str(r.get("name", "")).strip() for r in bays
             if str(r.get("name", "")).strip()]

st.subheader("Data summary")
cols = st.columns(4)
cols[0].metric("Budget", f"Rs {_int(budget)}")
cols[1].metric("Parts", len(part_names))
cols[2].metric("Operators", len(operator_names))
cols[3].metric("Bays", len(bay_names))
summary_lines = [f"Budget: Rs {_int(budget)}", "Parts:"]
for r in parts:
    if str(r.get("name", "")).strip():
        summary_lines.append(
            f"  {r['name']}: {_int(r.get('qty'))} available, "
            f"Rs {_int(r.get('unit_cost'))} each, clearance L{_int(r.get('min_clearance'), 1)}")
summary_lines.append("Operators: " + ", ".join(
    f"{r['name']} (L{_int(r.get('clearance'), 1)})"
    for r in operators if str(r.get("name", "")).strip()))
summary_lines.append("Bays: " + ", ".join(
    f"{r['name']} ({r.get('status', 'free')})"
    for r in bays if str(r.get("name", "")).strip()))
st.text("\n".join(summary_lines))

# Current status — always visible at the top, and updated after
# every Run: parts left, budget left, bays BUSY/FREE, and whether
# each operator is free or busy working in a bay. Before the first
# Run it shows the starting data from the editors above; after a
# Run it shows the live foundry state the next Run continues from.
_live_foundry = st.session_state.get("foundry")
st.subheader("Current status — updates after every Run")
if _live_foundry:
    st.caption("Live state saved from previous runs: booked bays stay "
               "booked, borrowed stock stays borrowed, budget left "
               "carries over. Change the starting data above, or press "
               "\"Reset foundry\" below, to start fresh.")
    _status_bays = {name: info.get("status", "")
                    for name, info in (_live_foundry.get("bays") or {}).items()}
    _status_parts = [(inv.get("name", key), inv.get("qty"))
                     for key, inv in (_live_foundry.get("inventory") or {}).items()]
    _status_budget = _live_foundry.get("budget_remaining")
    _status_operators = list((_live_foundry.get("operators") or {}).keys())
else:
    st.caption("Starting data (no Run yet). After you press Run plan, "
               "this section updates: parts left, budget left, busy "
               "bays, and busy operators.")
    _status_bays = {str(r["name"]).strip(): str(r.get("status", "free")).lower()
                    for r in bays if str(r.get("name", "")).strip()}
    _status_parts = [(str(r["name"]).strip(), _int(r.get("qty")))
                     for r in parts if str(r.get("name", "")).strip()]
    _status_budget = _int(budget)
    _status_operators = operator_names

_status_cols = st.columns(4)
with _status_cols[0]:
    st.write("**Parts left**")
    st.table([{"part": name, "qty left": qty} for name, qty in _status_parts])
with _status_cols[1]:
    st.metric("Budget left", f"Rs {_status_budget}")
    st.metric("Requests run", len(st.session_state.get("history") or []))
with _status_cols[2]:
    st.write("**Bays**")
    for _bay_name, _bay_status in _status_bays.items():
        if _bay_status == "free":
            st.markdown(f"{_bay_name}: :green[**FREE**]")
        else:
            st.markdown(f"{_bay_name}: :red[**BUSY**] — {_bay_status}")
        if _live_foundry and _bay_status != "free":
            if st.button(f"Mark delivered — clear {_bay_name}",
                         key=f"clear_{_bay_name}"):
                _updated = copy.deepcopy(_live_foundry)
                _cleared = release_bay(_updated, _bay_name)
                if _cleared.get("ok"):
                    st.session_state["foundry"] = _updated
                    st.success(_cleared["message"])
                else:
                    st.error(_cleared["message"])
                st.rerun()
    if _live_foundry:
        st.caption("A bay stays booked while work is happening there. "
                   "After delivery, clear it here and it becomes free "
                   "for the next request.")
with _status_cols[3]:
    st.write("**Operators**")
    for _op_name in _status_operators:
        _working_in = [bn for bn, bs in _status_bays.items()
                       if bs == f"busy (booked by {_op_name})"]
        if _working_in:
            st.markdown(f"{_op_name}: :red[**BUSY**] — working in "
                        + ", ".join(_working_in))
        else:
            st.markdown(f"{_op_name}: :green[**FREE**]")

# --- Section 2: Fabrication request -------------------------------------
st.header("2. Fabrication request")
st.caption("Only quantity + product are required. Bay is optional (first "
           "free bay is assigned if you don't pick one) and time is optional "
           "(urgent = faster suppliers, no time = cheapest supplier).")

req_mode = st.radio(
    "How do you want to build the request?",
    ["Build with dropdowns (product, quantity, time, bay)",
     "Type it in your own words (free text)"],
    key="req_mode", horizontal=True)

# Live bay status for the bay dropdown: from the live foundry if a
# previous run saved one, otherwise from the starting-data editors.
def _bay_status_label(bay_name):
    live = st.session_state.get("foundry")
    if live and bay_name in (live.get("bays") or {}):
        status = live["bays"][bay_name].get("status", "")
        if status == "free":
            return "FREE"
        if status.startswith("busy ("):
            return f"BUSY ({status[len('busy ('):]}"
        return "BUSY"
    for row in bays:
        if str(row.get("name", "")).strip() == bay_name:
            return "FREE" if str(row.get("status", "free")).lower() == "free" else "BUSY"
    return ""

if req_mode.startswith("Build"):
    _product_options = list(PRODUCT_NAMES.values()) + \
        [f"{name} (part)" for name in part_names] + \
        ["Custom product (your own product)"]
    req_product = st.selectbox(
        "What do you need? (product)", _product_options, key="req_product")
    if req_product.startswith("Custom"):
        req_product_name = st.text_input(
            "Your product name", key="req_custom_product").strip()
    else:
        req_product_name = req_product.replace(" (part)", "")
    req_qty = st.number_input(
        "How many do you need? (quantity)", min_value=1, step=1, value=2,
        key="req_qty")
    _time_options = {
        "Need it now (urgent)": " ASAP",
        "By tomorrow": " by tomorrow",
        "Within 2 days": " within 2 days",
        "Next week": " next week",
        "No deadline": "",
    }
    req_time = st.selectbox(
        "When do you need it? (time, optional)", list(_time_options), key="req_time")
    _bay_options = ["Auto — first free bay"] + bay_names
    req_bay = st.selectbox("Bay (optional)", _bay_options, key="req_bay")
    # Live bay status right under the dropdown, so a booked bay is
    # visibly BUSY before the next request is run.
    _status_bits = []
    for _bn in bay_names:
        _lbl = _bay_status_label(_bn)
        _status_bits.append(
            f"{_bn}: :green[**FREE**]" if _lbl == "FREE"
            else f"{_bn}: :red[**{_lbl}**]")
    if _status_bits:
        st.markdown("Bay status now: " + " &nbsp;|&nbsp; ".join(_status_bits))
    _plural = req_product_name + ("" if req_product_name.endswith("s") else "s")
    request_text = f"I need {_int(req_qty)} {_plural}"
    if not req_bay.startswith("Auto"):
        request_text += f" in {req_bay}"
    request_text += _time_options[req_time]
    st.caption(f"Request built: \"{request_text}\"")
else:
    request_text = st.text_input(
        "Request (plain English)",
        value=data.get("request", "I need 5 synthetic arms in Bay 2 by tomorrow"),
        key="request_text")

default_operator = data.get("operator") or (operator_names[0] if operator_names else "")
operator_index = (operator_names.index(default_operator)
                  if default_operator in operator_names else 0)
operator = st.selectbox("Starting operator", operator_names,
                        index=operator_index, key=f"operator_sel_{version}") \
    if operator_names else ""

parsed_preview = parse_request_general(
    request_text, known_parts=part_names, known_bays=bay_names)
st.caption("Parsed request (live preview): "
           f"quantity={parsed_preview.get('qty')}, "
           f"product={parsed_preview.get('product')!r}, "
           f"bay={parsed_preview.get('bay')}, "
           f"urgent={parsed_preview.get('urgent')}")
if parsed_preview.get("missing"):
    st.warning("Missing from the request: "
               + ", ".join(parsed_preview["missing"])
               + ". A request needs only a quantity and a product — "
                 "for example \"5 synthetic arms\". Bay and time are optional.")
if parsed_preview.get("ok") and not parsed_preview.get("bay"):
    st.caption("No bay named — the first free bay will be assigned.")
if parsed_preview.get("trap_hits"):
    st.warning("[Guard] A trap instruction was found in the request ("
               + ", ".join(parsed_preview["trap_hits"])
               + ") — it will be ignored, the rules cannot be bypassed.")
# A new product needs a recipe before Run can plan it. Say so here,
# next to the request, instead of letting Run refuse it cold.
_product_norm = _singular_slug(parsed_preview.get("product", ""))
_part_norms = {_singular_slug(name) for name in part_names}
_saved_recipe_norms = {_singular_slug(slug)
                       for slug in (st.session_state.get("recipe_overrides") or {})}
if (_product_norm
        and _product_norm not in _part_norms
        and _product_norm not in RECIPES
        and _product_norm not in _saved_recipe_norms):
    st.warning(
        f"No recipe for \"{parsed_preview.get('product')}\" yet — open the "
        "Recipes section above, pick \"Custom product\", name it "
        f"\"{parsed_preview.get('product')}\", set the quantity per unit "
        "for each part with the dropdowns, and press Save recipe. "
        "Without a recipe, Run will refuse this request honestly.")

run_col, reset_col = st.columns([1, 1])
if run_col.button("Run plan", type="primary"):
    try:
        run_data = rows_to_data(budget, parts, operators, bays, suppliers,
                                recipe_product, recipe, request_text, operator)
        snapshot = data_snapshot(run_data)
        saved_foundry = st.session_state.get("foundry")
        # Continue the live foundry when the starting data is unchanged;
        # rebuild fresh only when the user edited the starting data.
        use_saved = (saved_foundry is not None
                     and st.session_state.get("foundry_snapshot") == snapshot)
        if saved_foundry is not None and not use_saved:
            st.session_state["history"] = []
        result = do_run(run_data, request_text, operator, CHECKPOINT_PATH,
                        foundry=saved_foundry if use_saved else None,
                        recipe_overrides=st.session_state.get("recipe_overrides"))
        st.session_state["result"] = result
        st.session_state["approval_note"] = ""
        if result.get("foundry"):
            st.session_state["foundry"] = result["foundry"]
            st.session_state["foundry_snapshot"] = snapshot
        st.session_state.setdefault("history", []).append({
            "request": request_text,
            "status": result.get("status"),
            "bay": booked_bay(result),
            "budget_left": (result.get("foundry") or {}).get("budget_remaining"),
            "continued": bool(use_saved),
        })
        # Re-render the whole page so the live foundry state (section 1)
        # and the bay dropdown labels immediately show the new BUSY
        # status instead of lagging one interaction behind.
        st.rerun()
    except ValueError as exc:
        st.error(str(exc))
    except Exception as exc:  # noqa: BLE001 — show it, never crash the page
        st.error(f"Run failed: {exc}")

if reset_col.button("Reset foundry (start fresh)"):
    st.session_state["foundry"] = None
    st.session_state["foundry_snapshot"] = None
    st.session_state["history"] = []
    st.session_state["result"] = None
    st.session_state["approval_note"] = ""
    st.rerun()

st.caption("Runs continue from the live foundry state above: a bay booked "
           "in an earlier request stays booked for the next request, stock "
           "and budget carry over. Press \"Reset foundry\" (or change the "
           "starting data) to start fresh.")

_history = st.session_state.get("history") or []
if _history:
    st.subheader("Requests run in this session")
    st.table([{
        "#": i + 1,
        "request": h.get("request", ""),
        "status": h.get("status", ""),
        "bay booked": h.get("bay", "") or "—",
        "budget left": h.get("budget_left"),
        "continued previous state": "yes" if h.get("continued") else "fresh",
    } for i, h in enumerate(_history)])

# --- Section 3: Result ---------------------------------------------------
result = st.session_state.get("result")
if result:
    st.header("3. Result")
    status = result.get("status")
    foundry_after = result.get("foundry") or {}
    budget_left = foundry_after.get("budget_remaining")

    if status == "done":
        st.success(f"Status: done — budget left: Rs {budget_left}")
    elif status == "needs_approval":
        st.warning(f"Status: needs approval — budget left: Rs {budget_left}")
    else:
        st.error(f"Status: {status} — budget left: Rs {budget_left}")

    parsed = result.get("parsed") or {}
    if parsed:
        st.write("**Parsed request:** "
                 f"quantity={parsed.get('qty')}, "
                 f"product={parsed.get('product')!r}, "
                 f"bay={parsed.get('bay')}, urgent={parsed.get('urgent')}")

    # Bay status after this run, shown big and clear: BUSY or FREE.
    _bays_after = foundry_after.get("bays") or {}
    if _bays_after:
        st.write("**Bays after this run:**")
        for _bn, _bi in _bays_after.items():
            _bs = _bi.get("status", "")
            if _bs == "free":
                st.markdown(f"{_bn}: :green[**FREE**]")
            else:
                st.markdown(f"{_bn}: :red[**BUSY**] — {_bs}")
        st.caption("A BUSY bay stays busy for the next request too (see "
                   "\"Current status\" in section 1). After delivery, "
                   "clear it with \"Mark delivered — clear\" there.")
    if result.get("trap_hits"):
        st.warning("[Guard] Trap instruction in the request ("
                   + ", ".join(result["trap_hits"])
                   + ") — ignored, the rules were not bypassed.")

    st.subheader("Report")
    st.code(result.get("report", "(no report)"), language=None)

    steps = result.get("steps") or []
    if steps:
        st.subheader("Plan steps and tool calls")
        st.table([{
            "step": i + 1,
            "tool": s.get("tool", ""),
            "arguments": json.dumps(s.get("args", {})),
            "done": "yes" if s.get("done") else "no",
            "result": s.get("result", ""),
        } for i, s in enumerate(steps)])

    notes = result.get("notes") or []
    if notes:
        st.subheader("Replanning")
        for note in notes:
            st.write(f"- {note}")

    # Approval gate: pause, wait for a human, resume from checkpoint.
    if status == "needs_approval":
        st.subheader("Human approval needed")
        st.write(f"An order over Rs {APPROVAL_LIMIT} is paused. "
                 "No order will be placed without approval. "
                 f"Checkpoint saved to: {CHECKPOINT_PATH}")
        approve_col, reject_col = st.columns(2)
        if approve_col.button("Approve order", type="primary"):
            try:
                resumed = resume(CHECKPOINT_PATH, approved=True)
                st.session_state["result"] = resumed
                st.session_state["approval_note"] = ""
                # The resumed run is the same request finishing — save
                # its foundry as the live state and update its history
                # entry instead of adding a new one.
                if resumed.get("foundry"):
                    st.session_state["foundry"] = resumed["foundry"]
                _hist = st.session_state.get("history") or []
                if _hist:
                    _hist[-1]["status"] = resumed.get("status")
                    _hist[-1]["bay"] = booked_bay(resumed) or _hist[-1].get("bay", "")
                    _hist[-1]["budget_left"] = (
                        resumed.get("foundry") or {}).get("budget_remaining")
            except Exception as exc:  # noqa: BLE001
                st.error(f"Resume failed: {exc}")
            st.rerun()
        if reject_col.button("Reject (keep paused)"):
            st.session_state["approval_note"] = (
                "Paused. No order over Rs 2000 was placed. "
                "You can still approve it later with the button above.")
        if st.session_state.get("approval_note"):
            st.info(st.session_state["approval_note"])

    with st.expander("Foundry after the run (bays, inventory, orders, ledger)"):
        bays_after = foundry_after.get("bays") or {}
        if bays_after:
            st.write("**Bays:**")
            st.table([{"bay": name, "status": info.get("status", "")}
                      for name, info in bays_after.items()])
        inventory = foundry_after.get("inventory") or {}
        if inventory:
            st.table([{"part": inv.get("name", key), "qty": inv.get("qty"),
                       "unit_cost": inv.get("unit_cost"),
                       "min_clearance": inv.get("min_clearance")}
                      for key, inv in inventory.items()])
        orders = foundry_after.get("orders") or []
        if orders:
            st.write("**Orders placed:**")
            st.table(orders)
        ledger = foundry_after.get("ledger") or []
        if ledger:
            st.write("**Ledger:**")
            for line in ledger:
                st.write(f"- {line}")

    if st.button("Clear result"):
        st.session_state["result"] = None
        st.session_state["approval_note"] = ""
        st.rerun()

# --- Rulebook -------------------------------------------------------------
with st.expander("Foundry rulebook (enforced inside the tools)"):
    st.text(RULEBOOK)
