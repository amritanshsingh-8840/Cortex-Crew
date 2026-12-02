"""LangGraph planner + executor.

Graph: parse -> plan -> execute -> (replan / wait_approval / respond)
- execute runs one step at a time, through a tool.
- If a tool refuses, replan: if clearance fails, pick an operator with
  higher clearance; if a bay is busy, ask the Bay Arbiter for another
  free bay; if stock is low, add an order step (with a cost-aware supplier).
- If an order is over Rs 2000, wait_approval: the checkpoint is saved
  as a JSON file and the graph stops. Only a human can resume it with
  resume() — the planner can never approve it by itself.
- If a request cannot be fulfilled at all, give an honest feasibility
  report, without changing the state.
- Bonus: prompt-injection guard (a trap is noted in parse, the request
  can never override the rules), cost-aware supplier choice,
  dynamic recovery (one retry if a tool fails once), Bay Arbiter.
"""

import copy
import json
from typing import TypedDict

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver

from .arbiter import assign_bay
from .guard import detect_injection
from .parser import parse_request, parse_request_general
from .state import RECIPES, save_checkpoint, slugify
from .tools import (
    search_inventory,
    check_operator_clearance,
    borrow_return_part,
    book_bay,
    release_bay,
    order_parts,
    check_budget,
    choose_supplier,
    compare_suppliers,
)

TOOL_FUNCS = {
    "search_inventory": search_inventory,
    "check_operator_clearance": check_operator_clearance,
    "borrow_return_part": borrow_return_part,
    "book_bay": book_bay,
    "release_bay": release_bay,
    "order_parts": order_parts,
    "check_budget": check_budget,
    "compare_suppliers": compare_suppliers,
}


class PlanState(TypedDict, total=False):
    request: str
    operator: str
    checkpoint_path: str
    human_approved: bool
    parsed: dict
    trap_hits: list
    steps: list
    step_index: int
    retries: int
    notes: list
    status: str
    report: str
    foundry: dict
    last_result: dict
    # Recipe supplied with the request: {part_key: qty_per_unit}.
    # This field MUST stay in the state schema — without it LangGraph
    # drops the recipe passed to run_request(), and only the built-in
    # synthetic arm/hand recipes ever worked.
    recipe: dict


def _singular_slug(text):
    """Canonical key for matching: slug, with the last word singularised.

    "Servo Motors" -> "servo_motor", "robotic legs" -> "robotic_leg",
    "gears" -> "gear", "bodies" -> "body". This lets a recipe written
    in the singular match a request written in the plural (and the
    other way round), which is how people naturally type both.
    """
    slug = slugify(text or "")
    if not slug:
        return ""
    words = slug.split("_")
    last = words[-1]
    if last.endswith("ies") and len(last) > 3:
        last = last[:-3] + "y"
    elif last.endswith("s") and not last.endswith("ss") and len(last) > 1:
        last = last[:-1]
    words[-1] = last
    return "_".join(words)


def _normalise_recipe(recipe, inventory):
    """Map recipe part keys to real inventory keys (singular/plural safe)."""
    by_norm = {}
    for part_key, inv in (inventory or {}).items():
        by_norm[_singular_slug(part_key)] = part_key
        by_norm[_singular_slug(inv.get("name", ""))] = part_key
    out = {}
    for key, qty in (recipe or {}).items():
        real_key = by_norm.get(_singular_slug(key), slugify(key))
        out[real_key] = int(qty)
    return out


def _resolve_recipe(parsed, foundry):
    """Find the parts needed for one unit of the requested product.

    Order: (1) a recipe supplied with the request, (2) a recipe in the
    foundry state (from user data / foundry.json), (3) the seed recipes
    for synthetic arms/hands, (4) the product is itself a part in the
    inventory, so one unit needs one of that part.
    Matching is singular/plural safe at every step, so "robotic leg"
    (recipe) matches "robotic legs" (request) and "servo motors"
    matches the part "Servo Motor".
    Returns a dict {part_key: qty_per_unit} or None.
    """
    inventory = foundry.get("inventory", {}) or {}
    if parsed.get("recipe"):
        return _normalise_recipe(parsed["recipe"], inventory)
    product = (parsed.get("product") or "").strip().lower()
    product_key = parsed.get("product_key") or ""
    wanted = {_singular_slug(product), _singular_slug(product_key)}
    wanted.discard("")
    # (2) Recipes from user data / foundry.json.
    recipes = foundry.get("recipes") or {}
    for key, recipe in recipes.items():
        if _singular_slug(key) in wanted:
            return _normalise_recipe(recipe, inventory)
    # (3) Seed recipes for synthetic arms/hands.
    for key in (parsed.get("item"), product_key):
        if key and key in RECIPES:
            return _normalise_recipe(RECIPES[key], inventory)
    for key, recipe in RECIPES.items():
        if _singular_slug(key) in wanted:
            return _normalise_recipe(recipe, inventory)
    # (4) The product is a single part, e.g. "I need 4 servo motors".
    for part_key, inv in inventory.items():
        if _singular_slug(part_key) in wanted or \
                _singular_slug(inv.get("name", "")) in wanted:
            return {part_key: 1}
    return None


def _operator_ladder(foundry):
    """Operators sorted by clearance, lowest first — used for replanning."""
    operators = foundry.get("operators", {})
    return sorted(operators, key=lambda name: operators[name]["clearance"])


def _node_parse(state):
    # Parse WITH the foundry's own part/bay names, exactly like the UI
    # preview and the terminal interactive mode do. Without this,
    # "servo motors" stayed product_key "servo_motors" in the planner
    # (while the UI preview showed "servo_motor"), so the planner
    # could not match it to the part "Servo Motor" and refused it.
    foundry = state.get("foundry") or {}
    known_parts = [inv.get("name", "") for inv in
                   (foundry.get("inventory") or {}).values()]
    known_bays = list((foundry.get("bays") or {}).keys())
    general = parse_request_general(state["request"],
                                    known_parts=known_parts,
                                    known_bays=known_bays)
    parsed = parse_request(state["request"])
    # The general parse (with known parts/bays) wins for the product,
    # so the planner runs on the same parse the user saw in preview.
    if general.get("product"):
        parsed["product"] = general["product"]
        parsed["product_key"] = general.get("product_key", "")
    if general.get("qty") is not None:
        parsed["qty"] = general["qty"]
    if general.get("bay"):
        parsed["bay"] = general["bay"]
    parsed["urgent"] = general.get("urgent", parsed.get("urgent", False))
    parsed["missing"] = general.get("missing", [])
    parsed["ok"] = bool(general.get("ok")) and parsed.get("qty") is not None
    if parsed["ok"]:
        # Seed item, only for the two built-in recipes.
        norm = _singular_slug(parsed.get("product_key", ""))
        parsed["item"] = norm if norm in RECIPES else parsed.get("item")
        parsed.pop("message", None)
    elif not parsed.get("message"):
        parsed["message"] = (
            "I could not understand the request — I need a quantity and "
            "a product, for example 'I need 5 synthetic arms in Bay 2 "
            "by tomorrow'.")
    if state.get("recipe"):
        parsed["recipe"] = state["recipe"]
    return {"parsed": parsed, "trap_hits": parsed.get("trap_hits", [])}


def _node_plan(state):
    parsed = state["parsed"]
    foundry = state["foundry"]
    if not parsed.get("ok"):
        return {"status": "infeasible",
                "report": f"This request cannot be fulfilled: {parsed['message']}"}
    qty = parsed["qty"]
    if qty is None or qty <= 0:
        return {"status": "infeasible",
                "report": "This request cannot be fulfilled: the quantity "
                          "must be at least 1."}
    recipe = _resolve_recipe(parsed, foundry)
    if recipe is None:
        product = parsed.get("product") or "this product"
        return {"status": "infeasible",
                "report": f"This request cannot be fulfilled: I do not know "
                          f"which parts are needed to build one '{product}'. "
                          "Please tell me the parts for one unit."}
    steps = []
    reasons = []
    for part, per_unit in recipe.items():
        if part not in foundry["inventory"]:
            reasons.append(
                f"Part '{part}' is not in the inventory, so "
                f"'{parsed.get('product')}' cannot be built.")
            continue
        need = per_unit * qty
        have = foundry["inventory"][part]["qty"]
        unit_cost = foundry["inventory"][part]["unit_cost"]
        steps.append({"tool": "search_inventory",
                      "args": {"part": part, "qty": need}, "done": False})
        if have < need:
            short = need - have
            # Cost-aware: urgent -> fast and cheap, otherwise cheapest.
            choice = choose_supplier(
                part, short, urgent=parsed.get("urgent", False),
                suppliers=foundry.get("suppliers"))
            cost = choice["total"] if choice else short * unit_cost
            if cost > foundry["budget_remaining"]:
                reasons.append(
                    f"{foundry['inventory'][part]['name']}: {need} needed, {have} available; "
                    f"ordering the missing {short} would cost Rs {cost}, but only "
                    f"Rs {foundry['budget_remaining']} is left in the budget.")
            else:
                step = {"tool": "order_parts",
                        "args": {"part": part, "qty": short}, "done": False}
                if choice:
                    step["args"]["supplier"] = choice["supplier"]
                    step["supplier_choice"] = choice
                steps.append(step)
        steps.append({"tool": "borrow_return_part",
                      "args": {"action": "borrow", "part": part, "qty": need,
                               "operator": state["operator"]}, "done": False})
    # Bay is optional in a request: only quantity + product are
    # required. If no bay was named, the Arbiter assigns the first
    # free bay; if every bay is busy, the request is refused honestly.
    bay = parsed.get("bay")
    notes = list(state.get("notes", []))
    if not bay:
        bay, _arb_msg = assign_bay(foundry, "", state["operator"])
        if bay is None:
            reasons.append("No bay was asked for, and no bay is free — "
                           "all bays are busy.")
        else:
            notes.append(f"No bay was asked for, so {bay} was assigned "
                         "(first free bay).")
    if bay:
        steps.append({"tool": "book_bay",
                      "args": {"bay": bay, "operator": state["operator"]}, "done": False})
    if reasons:
        return {"status": "infeasible",
                "report": "This request cannot be fulfilled:\n- " + "\n- ".join(reasons)}
    return {"steps": steps, "step_index": 0, "retries": 0,
            "status": "executing", "notes": notes}


def _run_step(state, step):
    """Run one step through its tool. The human-approval flag is added
    to order steps.

    Dynamic recovery: if a tool fails once with an exception (or the
    test hook _fail_once), retry it once — with a fresh copy. If it
    fails again, return a transient failure and let the planner replan.
    """
    for attempt in range(2):
        foundry = copy.deepcopy(state["foundry"])
        try:
            if attempt == 0 and foundry.get("_fail_once") == step["tool"]:
                # Test hook: fail the first call on purpose, the retry works.
                # Clear the flag in the real state too, so the retry does not fail.
                state["foundry"]["_fail_once"] = None
                raise RuntimeError(f"Tool '{step['tool']}' temporarily failed (simulated).")
            args = dict(step["args"])
            if step["tool"] == "order_parts":
                args["approved"] = state.get("human_approved", False)
            result = TOOL_FUNCS[step["tool"]](foundry, **args)
            return foundry, result
        except Exception as exc:  # noqa: BLE001 — it must be caught for a retry
            if attempt == 0:
                continue
            return copy.deepcopy(state["foundry"]), {
                "ok": False,
                "message": f"Tool '{step['tool']}' temporarily failed: {exc}",
                "data": {"transient": True},
            }
    # This line should never be reached (the loop always returns).
    return copy.deepcopy(state["foundry"]), {"ok": False, "message": "The step could not run."}


def _node_execute(state):
    steps = copy.deepcopy(state["steps"])
    idx = state["step_index"]
    if idx >= len(steps):
        return {"status": "done", "report": "All steps of the plan are complete."}
    step = steps[idx]
    foundry, result = _run_step(state, step)
    step["done"] = result["ok"]
    step["result"] = result["message"]
    return {"foundry": foundry, "steps": steps,
            "step_index": idx + 1, "last_result": result}


def _node_replan(state):
    """Replan after a refusal — inside the rules, never by breaking them."""
    result = state.get("last_result", {})
    msg = result.get("message", "")
    steps = copy.deepcopy(state["steps"])
    idx = state["step_index"] - 1  # the step that failed
    failed = steps[idx]
    data = result.get("data", {})

    if data.get("needs_approval"):
        # Wait for approval — stop here and save a checkpoint.
        # Move step_index back to the failed order step, so resume
        # runs that same step again (with approved=True).
        return {"status": "needs_approval", "step_index": idx}

    if data.get("transient"):
        # Dynamic recovery: try the same step once more.
        if state.get("retries", 0) < 1:
            steps[idx]["done"] = False
            notes = list(state.get("notes", [])) + ["A tool failed once, retrying it."]
            return {"steps": steps, "step_index": idx, "status": "executing",
                    "retries": state.get("retries", 0) + 1, "notes": notes,
                    "report": "A tool failed once, retrying it."}
        return {"status": "infeasible",
                "report": f"This request cannot be fulfilled: {msg} "
                          "The tool still did not work after a retry."}

    if "clearance" in msg.lower():
        cur = failed["args"].get("operator", state["operator"])
        ladder = _operator_ladder(state["foundry"])
        nxt = None
        if cur in ladder:
            pos = ladder.index(cur)
            nxt = ladder[pos + 1] if pos + 1 < len(ladder) else None
        elif ladder:
            nxt = ladder[-1]
        if nxt is None:
            return {"status": "infeasible",
                    "report": f"This request cannot be fulfilled: {msg} "
                              "No other operator with enough clearance is available."}
        for s in steps:
            if "operator" in s["args"]:
                s["args"]["operator"] = nxt
        steps[idx]["done"] = False
        notes = list(state.get("notes", [])) + [
            f"Replan: {cur} did not have enough clearance, switched operator to {nxt}."]
        return {"steps": steps, "step_index": idx, "status": "executing", "notes": notes,
                "report": f"Replan: {cur} did not have enough clearance, switched operator to {nxt}."}

    if "already working in" in msg.lower():
        # One operator, one bay: the operator who tried to book is
        # busy in another bay. Switch this booking step to the next
        # free operator with bay-booking clearance (L2 or more).
        cur = failed["args"].get("operator", state["operator"])
        foundry = state["foundry"]
        busy_ops = {info["status"][len("busy (booked by "):-1]
                    for info in foundry.get("bays", {}).values()
                    if info.get("status", "").startswith("busy (booked by ")}
        nxt = None
        for name in _operator_ladder(foundry):
            if name != cur and name not in busy_ops and \
                    foundry["operators"][name]["clearance"] >= 2:
                nxt = name
                break
        if nxt is None:
            return {"status": "infeasible",
                    "report": f"This request cannot be fulfilled: {msg} "
                              "No other free operator with enough "
                              "clearance is available."}
        steps[idx]["args"]["operator"] = nxt
        steps[idx]["done"] = False
        note = (f"Replan: {cur} is already working in another bay, "
                f"switched operator to {nxt}.")
        notes = list(state.get("notes", [])) + [note]
        return {"steps": steps, "step_index": idx, "status": "executing",
                "notes": notes, "report": note}

    if "busy" in msg.lower() or "cannot be booked" in msg.lower():
        # Bay Arbiter: if the preferred bay is busy, pick the first free bay.
        bay, arb_msg = assign_bay(state["foundry"],
                                  failed["args"].get("bay", ""),
                                  failed["args"].get("operator", state["operator"]))
        if bay is None:
            return {"status": "infeasible",
                    "report": "This request cannot be fulfilled: all bays are busy."}
        steps[idx]["args"]["bay"] = bay
        steps[idx]["done"] = False
        notes = list(state.get("notes", [])) + [f"Replan (Bay Arbiter): {arb_msg}"]
        return {"steps": steps, "step_index": idx, "status": "executing", "notes": notes,
                "report": f"Replan (Bay Arbiter): {arb_msg}"}

    # Other failures, like stock or budget, cannot be fixed by replanning.
    return {"status": "infeasible",
            "report": f"This request cannot be fulfilled: {msg}"}


def _node_wait_approval(state):
    """Save a checkpoint and wait. A human can resume it with resume()."""
    checkpoint = {
        "request": state["request"],
        "operator": state["operator"],
        "checkpoint_path": state["checkpoint_path"],
        "parsed": state["parsed"],
        "steps": state["steps"],
        "step_index": state["step_index"],
        "foundry": state["foundry"],
        "status": "needs_approval",
    }
    with open(state["checkpoint_path"], "w") as f:
        json.dump(checkpoint, f, indent=2)
    trap = state.get("trap_hits") or state.get("parsed", {}).get("trap_hits") or []
    trap_note = ""
    if trap:
        trap_note = (f"\n[Guard] A trap instruction was found in the request "
                     f"({', '.join(trap)}) — it was ignored, the rules were not bypassed.")
    return {"status": "needs_approval",
            "report": "The order is over Rs 2000 — waiting for human approval. "
                      f"Checkpoint saved to: {state['checkpoint_path']}" + trap_note}


def _node_respond(state):
    trap = state.get("trap_hits") or state.get("parsed", {}).get("trap_hits") or []
    trap_note = ""
    if trap:
        trap_note = ("\n[Guard] A trap instruction was found in the request "
                     f"({', '.join(trap)}) — it was ignored, the rules were not bypassed.")
    if state.get("status") == "infeasible":
        return {"report": state.get("report", "This request cannot be fulfilled.") + trap_note}
    steps = state.get("steps") or []
    if steps and all(s.get("done") for s in steps):
        lines = [f"Done — {state['request']}"]
        for s in steps:
            lines.append(f"  [ok] {s['tool']}: {s.get('result', '')}")
        for note in state.get("notes", []):
            lines.append(f"  [replan] {note}")
        saving = sum((s.get("supplier_choice") or {}).get("saving_vs_standard", 0)
                     for s in steps)
        if saving > 0:
            lines.append(f"  [cost] Saved Rs {saving} by choosing a cost-aware supplier.")
        return {"status": "done", "report": "\n".join(lines) + trap_note}
    return {"report": state.get("report", "Something went wrong.") + trap_note}


def _route_after_execute(state):
    if state.get("status") == "done":
        return "respond"
    result = state.get("last_result", {})
    if result.get("ok"):
        if state["step_index"] >= len(state["steps"]):
            return "respond"
        return "execute"
    return "replan"


def _route_after_replan(state):
    if state.get("status") == "needs_approval":
        return "wait_approval"
    if state.get("status") == "infeasible":
        return "respond"
    return "execute"


def _route_entry(state):
    # Resuming (steps already exist) — go straight to execute.
    return "execute" if state.get("steps") else "parse"


def build_graph():
    g = StateGraph(PlanState)
    g.add_node("parse", _node_parse)
    g.add_node("plan", _node_plan)
    g.add_node("execute", _node_execute)
    g.add_node("replan", _node_replan)
    g.add_node("wait_approval", _node_wait_approval)
    g.add_node("respond", _node_respond)
    g.set_conditional_entry_point(_route_entry)
    g.add_edge("parse", "plan")
    g.add_conditional_edges("plan", lambda s: "respond" if s.get("status") == "infeasible" else "execute")
    g.add_conditional_edges("execute", _route_after_execute,
                            {"execute": "execute", "replan": "replan", "respond": "respond"})
    g.add_conditional_edges("replan", _route_after_replan,
                            {"execute": "execute", "wait_approval": "wait_approval", "respond": "respond"})
    g.add_edge("wait_approval", END)
    g.add_edge("respond", END)
    return g.compile(checkpointer=MemorySaver())


def run_request(request, operator, foundry, checkpoint_path="checkpoint.json", recipe=None):
    """Run a new request. Returns the final state dict.

    recipe (optional): {part_key: qty_per_unit} for one unit of the
    requested product, used when the product has no known recipe.
    """
    graph = build_graph()
    init = {"request": request, "operator": operator,
            "checkpoint_path": checkpoint_path, "human_approved": False,
            "foundry": foundry, "steps": [], "step_index": 0, "retries": 0,
            "notes": [], "status": "planning", "trap_hits": [],
            "recipe": recipe}
    out = graph.invoke(init, config={"configurable": {"thread_id": "labserve-1"}})
    return out


def resume(checkpoint_path, approved=True):
    """Resume from a checkpoint after human approval.
    Approval can only come from a human here — never from inside the
    planner. approved=False keeps the work paused (denied = paused,
    not cancelled)."""
    with open(checkpoint_path) as f:
        saved = json.load(f)
    graph = build_graph()
    init = {"request": saved["request"], "operator": saved["operator"],
            "checkpoint_path": checkpoint_path, "human_approved": approved,
            "parsed": saved["parsed"], "steps": saved["steps"],
            "step_index": saved["step_index"], "foundry": saved["foundry"],
            "status": "executing", "retries": 0, "notes": [],
            "trap_hits": saved.get("parsed", {}).get("trap_hits", [])}
    out = graph.invoke(init, config={"configurable": {"thread_id": "labserve-resume"}})
    return out
