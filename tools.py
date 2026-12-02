"""The 6 MCP tools. Rule enforcement happens inside the tools — a bad
request is refused by the tool itself, with a reason. The planner only
reacts to the tool's answer; it can never break a rule itself.

Every tool returns a dict: {"ok": bool, "message": str, "data": ...}
The state only changes when ok=True.
"""

from .state import APPROVAL_LIMIT, SUPPLIERS, default_suppliers_for_part


def _fail(message, data=None):
    return {"ok": False, "message": message, "data": data or {}}


def _ok(message, data=None):
    return {"ok": True, "message": message, "data": data or {}}


def _suppliers_for(state, part):
    """Supplier list for a part: from the foundry state if given,
    otherwise from the seed list, otherwise a default list built
    from the part's unit cost."""
    suppliers = (state or {}).get("suppliers") or {}
    if part in suppliers:
        return suppliers[part]
    if part in SUPPLIERS:
        return SUPPLIERS[part]
    inv = (state or {}).get("inventory", {}).get(part)
    if inv is not None:
        return default_suppliers_for_part(inv["unit_cost"])
    return []


def search_inventory(state, part, qty):
    """Tool 1: search the inventory for a part — how many, at what price."""
    inv = state["inventory"].get(part)
    if inv is None:
        return _fail(f"Part '{part}' is not in the inventory.")
    return _ok(
        f"{inv['name']}: {inv['qty']} available, Rs {inv['unit_cost']} each.",
        {"part": part, "available": inv["qty"], "unit_cost": inv["unit_cost"]},
    )


def check_operator_clearance(state, operator, level):
    """Tool 2: check an operator's clearance level."""
    op = state["operators"].get(operator)
    if op is None:
        return _fail(f"Operator '{operator}' is not registered in the foundry.")
    if op["clearance"] >= level:
        return _ok(
            f"{operator} has clearance L{op['clearance']}, L{level} is needed — pass.",
            {"operator": operator, "clearance": op["clearance"]},
        )
    return _fail(
        f"{operator} has clearance L{op['clearance']}, but L{level} is needed — fail. "
        "An operator with higher clearance is needed for this work."
    )


def borrow_return_part(state, action, part, qty, operator):
    """Tool 3: borrow a part, or return it."""
    if action not in ("borrow", "return"):
        return _fail("Action must be 'borrow' or 'return'.")
    inv = state["inventory"].get(part)
    if inv is None:
        return _fail(f"Part '{part}' is not in the inventory.")

    if action == "borrow":
        # Rule: clearance first, then stock.
        clear = check_operator_clearance(state, operator, inv["min_clearance"])
        if not clear["ok"]:
            return _fail(f"Borrow refused: {clear['message']}")
        if inv["qty"] < qty:
            return _fail(
                f"Borrow refused: only {inv['qty']} {inv['name']} left, "
                f"{qty} needed. Order more first."
            )
        inv["qty"] -= qty
        key = f"{operator}:{part}"
        state["borrowed"][key] = state["borrowed"].get(key, 0) + qty
        state["ledger"].append(f"{operator} borrowed {qty}x {inv['name']}.")
        return _ok(f"{operator} borrowed {qty}x {inv['name']}.",
                   {"part": part, "qty": qty, "remaining": inv["qty"]})

    key = f"{operator}:{part}"
    if state["borrowed"].get(key, 0) < qty:
        return _fail(
            f"Return refused: {operator} borrowed only "
            f"{state['borrowed'].get(key, 0)} {inv['name']}, "
            f"so {qty} cannot be returned."
        )
    inv["qty"] += qty
    state["borrowed"][key] -= qty
    state["ledger"].append(f"{operator} returned {qty}x {inv['name']}.")
    return _ok(f"{operator} returned {qty}x {inv['name']}.",
               {"part": part, "qty": qty, "remaining": inv["qty"]})


def book_bay(state, bay, operator):
    """Tool 4: book a fabrication bay."""
    b = state["bays"].get(bay)
    if b is None:
        return _fail(f"There is no bay called '{bay}'.")
    if b["status"] != "free":
        return _fail(f"{bay} is currently {b['status']} — it cannot be booked. Try another bay.")
    clear = check_operator_clearance(state, operator, 2)
    if not clear["ok"]:
        return _fail(f"Bay booking refused: {clear['message']}")
    # Rule: one operator can work in only one bay at a time. An
    # operator who already booked a bay is busy there until that
    # bay is cleared after delivery (release_bay).
    busy_in = [name for name, info in state["bays"].items()
               if info["status"] == f"busy (booked by {operator})"]
    if busy_in:
        return _fail(
            f"Bay booking refused: {operator} is already working in "
            f"{busy_in[0]} — one operator can work in only one bay at "
            "a time. Pick another operator, or clear that bay first.")
    b["status"] = f"busy (booked by {operator})"
    state["ledger"].append(f"{bay} booked for {operator}.")
    return _ok(f"{bay} is booked for {operator}.", {"bay": bay})


def release_bay(state, bay, operator=None):
    """Tool 8: clear a bay after delivery — booked/busy -> free.

    A bay stays booked after a plan finishes (the work is happening
    there). When the product is delivered, the bay is cleared with
    this tool and becomes free for the next request. Parts already
    borrowed stay borrowed — they went into the delivered product,
    they do not come back to the shelf.
    """
    b = state["bays"].get(bay)
    if b is None:
        return _fail(f"There is no bay called '{bay}'.")
    if b["status"] == "free":
        return _fail(f"{bay} is already free — there is nothing to clear.")
    if operator is not None and operator not in state.get("operators", {}):
        return _fail(f"Operator '{operator}' is not registered in the foundry.")
    was = b["status"]
    b["status"] = "free"
    who = f" by {operator}" if operator else ""
    state["ledger"].append(f"{bay} cleared after delivery{who} (was: {was}).")
    return _ok(f"{bay} cleared after delivery — it is free now (was: {was}).",
               {"bay": bay, "was": was})


def order_parts(state, part, qty, approved=False, supplier=None):
    """Tool 5: order parts. Over Rs 2000, approved=True is needed —
    approval can only come from a human, the planner can never set
    approved=True by itself.

    supplier: "Standard" (default, inventory price), "Budget" (cheap,
    slow) or "Express" (expensive, fast). An unknown supplier is refused.
    """
    inv = state["inventory"].get(part)
    if inv is None:
        return _fail(f"Part '{part}' cannot be ordered — it is not in the catalogue.")
    if supplier is None:
        supplier = "Standard"
    options = {s["supplier"]: s for s in _suppliers_for(state, part)}
    if supplier not in options:
        return _fail(
            f"Supplier '{supplier}' is not available for {inv['name']}. "
            f"Available: {', '.join(options)}."
        )
    unit_cost = options[supplier]["unit_cost"]
    total = unit_cost * qty
    if total > APPROVAL_LIMIT and not approved:
        return _fail(
            f"Order paused: {qty}x {inv['name']} = Rs {total}, which is over "
            f"Rs {APPROVAL_LIMIT} — human approval is needed first. "
            "No order will be placed without approval.",
            {"needs_approval": True, "total": total},
        )
    if total > state["budget_remaining"]:
        return _fail(
            f"Order refused: Rs {total} is needed, but only "
            f"Rs {state['budget_remaining']} is left in the budget."
        )
    state["budget_remaining"] -= total
    inv["qty"] += qty
    state["orders"].append({"part": part, "qty": qty, "total": total,
                            "approved": approved, "supplier": supplier,
                            "unit_cost": unit_cost})
    state["ledger"].append(f"Order: {qty}x {inv['name']} = Rs {total} ({supplier}).")
    return _ok(f"Order placed: {qty}x {inv['name']} = Rs {total} ({supplier}).",
               {"part": part, "qty": qty, "total": total, "supplier": supplier})


def choose_supplier(part, qty, urgent=False, suppliers=None):
    """Cost-aware choice (bonus): pick the best supplier for a part.

    - Urgent: the cheapest supplier that can deliver in 2 days.
    - Not urgent: the cheapest supplier (Budget), even if it is slow.
    Returns a dict: supplier, unit_cost, days, total, saving_vs_standard.
    """
    if suppliers is not None:
        options = suppliers.get(part, []) if isinstance(suppliers, dict) else suppliers
    else:
        options = _suppliers_for({}, part)
    if not options:
        return None
    standard = next((s for s in options if s["supplier"] == "Standard"), options[0])
    if urgent:
        eligible = [s for s in options if s["days"] <= 2]
        picked = min(eligible, key=lambda s: s["unit_cost"]) if eligible else standard
    else:
        picked = min(options, key=lambda s: s["unit_cost"])
    return {"supplier": picked["supplier"], "unit_cost": picked["unit_cost"],
            "days": picked["days"], "total": picked["unit_cost"] * qty,
            "saving_vs_standard": (standard["unit_cost"] - picked["unit_cost"]) * qty}


def compare_suppliers(state, part, qty):
    """Tool 7 (bonus): compare all suppliers by price and delivery time.

    This changes no state — it only gives information, so the planner
    can look first, then pick the cheapest/fastest supplier.
    """
    inv = state["inventory"].get(part)
    if inv is None:
        return _fail(f"Part '{part}' is not in the catalogue.")
    rows = [{"supplier": s["supplier"], "unit_cost": s["unit_cost"],
             "days": s["days"], "total": s["unit_cost"] * qty}
            for s in _suppliers_for(state, part)]
    cheapest = min(rows, key=lambda r: r["total"])
    fastest = min(rows, key=lambda r: r["days"])
    return _ok(f"{inv['name']}: cheapest is {cheapest['supplier']} "
               f"(Rs {cheapest['total']}), fastest is {fastest['supplier']} "
               f"({fastest['days']} days).",
               {"part": part, "options": rows,
                "cheapest": cheapest["supplier"], "fastest": fastest["supplier"]})


def check_budget(state):
    """Tool 6: how much budget is left."""
    return _ok(f"Rs {state['budget_remaining']} is left in the budget.",
               {"budget_remaining": state["budget_remaining"]})
