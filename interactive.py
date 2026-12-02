"""Interactive mode — user-input-first.

First take ALL data from the user, then give the output. The fixed
seed data is not used here (except as an example in foundry.json).

Run it with:
    python -m labserve.interactive
    python -m labserve.interactive --data foundry.json
    python -m labserve.interactive --data foundry.json --yes

Step by step, in plain English, it asks for:
  1. budget (default 50000)
  2. parts: name, quantity available, unit price, clearance level needed
  3. operators: name, clearance level
  4. bays: name (free by default)
  5. suppliers (optional — defaults are used if skipped)
  6. fabrication request in free text, for example
     "I need 5 synthetic arms in Bay 2 by tomorrow"
  7. if the product is new, the parts needed for one unit of it
  8. which operator should start the work

Then it shows a short summary and asks "Proceed? (y/n)" before
running. The planner then runs on THAT user-provided data, with the
same rules as the demo: rule enforcement inside the tools, replanning
on refusal, human approval over Rs 2000, checkpoint/resume, honest
feasibility, prompt-injection guard, and cost-aware supplier choice.
"""

import argparse
import json
import os
import sys
import tempfile

from .parser import parse_request_general
from .planner import _singular_slug, resume, run_request
from .state import PRODUCT_NAMES, RECIPES, build_state, slugify


def load_foundry_json(path):
    """Load foundry data from a JSON file. Raises ValueError with a
    clear message if the file is missing or the data is invalid."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        raise ValueError(f"File not found: {path}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"File {path} is not valid JSON: {exc}")
    if not isinstance(data, dict):
        raise ValueError("Foundry data must be a JSON object.")
    # Validate early, so a bad file fails before any work starts.
    build_state(data)
    return data


def _ask_text(input_func, print_func, prompt, default=None):
    """Ask for text. An empty answer returns the default (or '')."""
    answer = input_func(prompt).strip()
    if not answer:
        return default if default is not None else ""
    return answer


def _ask_int(input_func, print_func, prompt, default=None, minimum=None):
    """Ask for a whole number. Repeats the question until it gets one."""
    while True:
        answer = input_func(prompt).strip()
        if not answer and default is not None:
            return default
        try:
            value = int(answer)
        except ValueError:
            print_func("Please enter a whole number, for example 5.")
            continue
        if minimum is not None and value < minimum:
            print_func(f"Please enter a number of at least {minimum}.")
            continue
        return value


def _ask_yes_no(input_func, print_func, prompt, default=True):
    """Ask a yes/no question. Returns True for yes, False for no."""
    hint = "Y/n" if default else "y/N"
    while True:
        answer = input_func(f"{prompt} [{hint}] ").strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print_func("Please answer y (yes) or n (no).")


def collect_inputs(input_func=input, print_func=print):
    """Collect all foundry data from the user, step by step.

    Returns a data dict in the foundry.json format, or None if the
    user says no at the "Proceed?" step.
    """
    print_func("LabServe — interactive mode")
    print_func("First I will take all the data from you, then I will run the plan.")
    print_func("Press Enter to accept the default shown in [brackets].")
    print_func("")

    budget = _ask_int(input_func, print_func,
                      "Budget in Rs [50000]: ", default=50000, minimum=0)

    # --- Parts ---
    print_func("\nParts — enter at least one part. Type 'done' when finished.")
    parts = []
    while True:
        name = _ask_text(input_func, print_func,
                         "Part name (or 'done'): ")
        if name.lower() == "done":
            if parts:
                break
            print_func("Please enter at least one part.")
            continue
        if not name:
            continue
        qty = _ask_int(input_func, print_func,
                       f"  Quantity of {name} available: ", minimum=0)
        unit_cost = _ask_int(input_func, print_func,
                             f"  Unit price of {name} in Rs: ", minimum=0)
        clearance = _ask_int(input_func, print_func,
                             f"  Minimum clearance level for {name} (1-3) [1]: ",
                             default=1, minimum=1)
        parts.append({"name": name, "qty": qty, "unit_cost": unit_cost,
                      "min_clearance": clearance})

    # --- Operators ---
    print_func("\nOperators — enter at least one operator. Type 'done' when finished.")
    operators = []
    while True:
        name = _ask_text(input_func, print_func,
                         "Operator name (or 'done'): ")
        if name.lower() == "done":
            if operators:
                break
            print_func("Please enter at least one operator.")
            continue
        if not name:
            continue
        clearance = _ask_int(input_func, print_func,
                             f"  Clearance level for {name} (1-3): ",
                             minimum=1)
        operators.append({"name": name, "clearance": clearance})

    # --- Bays ---
    print_func("\nBays — enter at least one bay. Type 'done' when finished.")
    bays = []
    while True:
        name = _ask_text(input_func, print_func,
                         "Bay name, for example Bay 1 (or 'done'): ")
        if name.lower() == "done":
            if bays:
                break
            print_func("Please enter at least one bay.")
            continue
        if not name:
            continue
        status = _ask_text(input_func, print_func,
                           f"  Is {name} free or busy? [free]: ", default="free")
        status = status.lower() if status.lower() in ("free", "busy") else "free"
        bays.append({"name": name, "status": status})

    # --- Suppliers (optional) ---
    suppliers = None
    if _ask_yes_no(input_func, print_func,
                   "Do you want to enter custom suppliers?", default=False):
        suppliers = {}
        for part in parts:
            key = slugify(part["name"])
            print_func(f"Suppliers for {part['name']} "
                       f"(Standard price is Rs {part['unit_cost']}):")
            budget_cost = _ask_int(
                input_func, print_func,
                "  Budget supplier price in Rs (Enter for default): ",
                default=max(1, int(round(part["unit_cost"] * 0.85))), minimum=0)
            express_cost = _ask_int(
                input_func, print_func,
                "  Express supplier price in Rs (Enter for default): ",
                default=int(round(part["unit_cost"] * 1.25)), minimum=0)
            suppliers[key] = [
                {"supplier": "Standard", "unit_cost": part["unit_cost"], "days": 2},
                {"supplier": "Budget", "unit_cost": budget_cost, "days": 5},
                {"supplier": "Express", "unit_cost": express_cost, "days": 1},
            ]

    # --- Request ---
    # Only quantity + product are required. Bay and time are optional:
    # no bay named -> first free bay is assigned; no time named ->
    # not urgent (cheapest supplier), "by tomorrow"/"ASAP" -> urgent.
    print_func("\nFabrication request — type it in plain English, for example:")
    print_func('  "I need 5 synthetic arms"  (quantity + product is enough)')
    print_func('  "I need 5 synthetic arms in Bay 2 by tomorrow"  (bay and time are optional)')
    print_func("Built-in products (recipe already known): "
               + ", ".join(PRODUCT_NAMES.values())
               + ". A part name also works, e.g. \"4 servo motors\". "
                 "Any other product: I will ask which parts one unit needs.")
    request = _ask_text(input_func, print_func, "Request: ")
    part_names = [p["name"] for p in parts]
    bay_names = [b["name"] for b in bays]
    parsed = parse_request_general(request, known_parts=part_names,
                                   known_bays=bay_names)
    # Ask for a missing quantity/product instead of failing.
    # Bay and time are never asked for — they are optional.
    while not parsed["ok"]:
        if "quantity" in parsed["missing"]:
            qty = _ask_int(input_func, print_func,
                           "How many units do you need? ", minimum=1)
            request = f"{request} {qty} units"
            parsed = parse_request_general(request, known_parts=part_names,
                                           known_bays=bay_names)
            parsed["qty"] = qty
        if "product" in parsed["missing"]:
            product = _ask_text(input_func, print_func,
                                "What product do you need? For example: synthetic arms ")
            parsed["product"] = product
            parsed["product_key"] = slugify(product)
            parsed["missing"] = [m for m in parsed["missing"] if m != "product"]
            parsed["ok"] = bool(parsed.get("qty")) and bool(product)
        if parsed["ok"]:
            break
        if not parsed["ok"] and not parsed["missing"]:
            break

    # --- Recipe: which parts does one unit need? ---
    recipe = None
    product = parsed.get("product", "")
    product_key = parsed.get("product_key", "")
    part_keys = {slugify(p["name"]): p["name"] for p in parts}
    if product_key in part_keys or product.lower() in [n.lower() for n in part_names]:
        # The product is itself a part: one unit needs one of that part.
        key = product_key if product_key in part_keys else slugify(product)
        recipe = {key: 1}
    elif product_key in RECIPES or _singular_slug(product_key) in RECIPES:
        # Built-in recipe (arm, hand, leg, sensor unit, drone, gripper,
        # exoskeleton frame) — no need to ask.
        recipe = None
    else:
        print_func(f"\nFor one '{product}', which parts are needed?")
        print_func(f"Available parts: {', '.join(part_names)}")
        recipe = {}
        while True:
            part_name = _ask_text(
                input_func, print_func,
                "Part name (or 'done'): ")
            if part_name.lower() == "done":
                if recipe:
                    break
                print_func("Please enter at least one part for one unit.")
                continue
            if not part_name:
                continue
            key = slugify(part_name)
            if key not in part_keys:
                print_func(f"'{part_name}' is not in the parts list. "
                           f"Available parts: {', '.join(part_names)}")
                continue
            per_unit = _ask_int(input_func, print_func,
                                f"  How many {part_name} per unit? ", minimum=1)
            recipe[key] = per_unit

    # --- Starting operator ---
    operator_names = [o["name"] for o in operators]
    print_func(f"\nOperators: {', '.join(operator_names)}")
    operator = _ask_text(input_func, print_func,
                         f"Which operator should start the work? [{operator_names[0]}]: ",
                         default=operator_names[0])
    if operator not in operator_names:
        print_func(f"'{operator}' is not in the list, using {operator_names[0]}.")
        operator = operator_names[0]

    data = {
        "budget": budget,
        "parts": parts,
        "operators": operators,
        "bays": bays,
        "request": request,
        "operator": operator,
    }
    if suppliers:
        data["suppliers"] = suppliers
    if recipe:
        data["recipe"] = {"product": product, "parts_per_unit": recipe}
    elif parsed.get("product"):
        data["recipe"] = {"product": parsed["product"],
                          "parts_per_unit": recipe or {}}
        if not recipe:
            data.pop("recipe")

    # --- Summary + Proceed? ---
    print_func("\n--- Summary of your data ---")
    print_func(f"Budget: Rs {budget}")
    print_func("Parts:")
    for part in parts:
        print_func(f"  {part['name']}: {part['qty']} available, "
                   f"Rs {part['unit_cost']} each, clearance L{part['min_clearance']}")
    operator_summary = ", ".join(
        name + " (L" + str(op["clearance"]) + ")" for name, op in
        [(o["name"], o) for o in operators])
    bay_summary = ", ".join(
        b["name"] + " (" + b["status"] + ")" for b in bays)
    print_func("Operators: " + operator_summary)
    print_func("Bays: " + bay_summary)
    print_func(f"Request: {request}")
    print_func(f"Starting operator: {operator}")
    if recipe:
        print_func(f"Parts for one '{product}': {recipe}")
    if not _ask_yes_no(input_func, print_func, "Proceed?", default=True):
        print_func("Cancelled. No plan was run.")
        return None
    return data


def run_interactive(data, checkpoint_path, input_func=input, print_func=print,
                    auto_approve=False, ask_clear=False):
    """Run the planner on user-provided data and print the result.

    Returns the final planner state. If an order needs human approval,
    asks the user in the terminal; 'yes' resumes with approval,
    'no' leaves the work paused (no order over Rs 2000 is placed).
    With ask_clear=True, a finished run asks whether the product has
    been delivered — 'yes' clears the booked bay (release_bay) so it
    is free for the next request.
    """
    foundry = build_state(data)
    request = data["request"]
    operator = data.get("operator") or next(iter(foundry["operators"]))
    # Only hand the recipe to the planner as "the recipe for this
    # request" when it is actually FOR the requested product. A data
    # file may carry a recipe for a different product (foundry.json
    # carries the synthetic-arm recipe) — passing that blindly made
    # every other request build arm parts. The recipe still reaches
    # the planner through build_state(), keyed by its own product
    # name, and is only used when the names match (singular/plural
    # safe).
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
    out = run_request(request, operator, foundry, checkpoint_path, recipe=recipe)
    print_func("\n--- Result ---")
    print_func(out.get("report", "(no report)"))
    print_func(f"Status: {out.get('status')}, "
               f"budget left: Rs {out['foundry']['budget_remaining']}")
    if out.get("status") == "needs_approval":
        if auto_approve:
            print_func("[human] Approving (auto-approve was set).")
            out = resume(checkpoint_path, approved=True)
            print_func("\n--- Result after approval ---")
            print_func(out.get("report", "(no report)"))
            print_func(f"Status: {out.get('status')}, "
                       f"budget left: Rs {out['foundry']['budget_remaining']}")
        elif _ask_yes_no(input_func, print_func,
                         "Approve this order?", default=True):
            out = resume(checkpoint_path, approved=True)
            print_func("\n--- Result after approval ---")
            print_func(out.get("report", "(no report)"))
            print_func(f"Status: {out.get('status')}, "
                       f"budget left: Rs {out['foundry']['budget_remaining']}")
        else:
            print_func("Paused. No order over Rs 2000 was placed. "
                       "Run again later to approve it.")
    if ask_clear and out.get("status") == "done":
        booked = [name for name, info in out["foundry"]["bays"].items()
                  if info.get("status", "").startswith("busy (booked by")]
        for bay in booked:
            if _ask_yes_no(input_func, print_func,
                           f"Delivered? Clear {bay} now?", default=False):
                from .tools import release_bay
                cleared = release_bay(out["foundry"], bay, operator)
                print_func(cleared["message"])
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="LabServe interactive mode — first take all data "
                    "from the user, then run the plan.")
    parser.add_argument("--data", help="JSON file with foundry data, e.g. foundry.json")
    parser.add_argument("--checkpoint", default=os.path.join(
        tempfile.gettempdir(), "labserve-interactive-checkpoint.json"),
        help="Path of the checkpoint file for approval pauses")
    parser.add_argument("--yes", action="store_true",
                        help="Skip the Proceed question and auto-approve orders")
    args = parser.parse_args(argv)

    try:
        if args.data:
            data = load_foundry_json(args.data)
            # A JSON file may not have a request/operator yet — ask for them.
            if not data.get("request"):
                data["request"] = input("Request: ").strip()
            if not data.get("operator"):
                names = [o["name"] for o in data["operators"]]
                answer = input(f"Which operator should start? [{names[0]}]: ").strip()
                data["operator"] = answer or names[0]
            if not args.yes:
                print("Loaded data from", args.data)
                print(f"Request: {data['request']}")
                if input("Proceed? [Y/n] ").strip().lower() in ("n", "no"):
                    print("Cancelled. No plan was run.")
                    return 0
            run_interactive(data, args.checkpoint, auto_approve=args.yes,
                            ask_clear=not args.yes)
            return 0

        data = collect_inputs()
        if data is None:
            return 0
        run_interactive(data, args.checkpoint, ask_clear=True)
        return 0
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        return 0
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
