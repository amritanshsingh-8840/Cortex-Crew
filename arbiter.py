"""Multi-agent Bay Arbiter (bonus).

Problem: if two teams ask for the same bay, only one team should get
it, and the other should get a different free bay. The arbiter does
the check and the booking in one function — so no other team can take
that bay in between (an atomic assign).

In this single-process demo this is a simple dict check; the idea is
the same as a lock/transaction in a real multi-agent system.
"""


def assign_bay(state, preferred_bay, operator):
    """Choose a bay for one team — the preferred bay if it is free,
    otherwise the first free bay. Refuse if no bay is free.

    Returns: (bay_name or None, message). The state is not changed —
    this only makes a choice.
    """
    bays = state["bays"]
    if bays.get(preferred_bay, {}).get("status") == "free":
        return preferred_bay, f"{preferred_bay} is free, so {operator} gets it."
    free = [b for b, v in bays.items() if v["status"] == "free"]
    if not free:
        return None, "No bay is free — all bays are busy."
    return free[0], f"{preferred_bay} was busy, so {free[0]} is given instead."


def arbitrate(state, requests):
    """Settle bay requests from several teams at once.

    requests: [{"operator": "Aarav", "preferred_bay": "Bay 2"}, ...]
    Each request gets a different free bay (first come, first served);
    a bay is booked in the state as soon as it is given, so two teams
    never get the same bay.

    Returns: [{"operator": ..., "bay": ... or None, "message": ...}, ...]
    """
    out = []
    for req in requests:
        # One operator, one bay: an operator already working in a
        # bay cannot be given a second one.
        busy_in = [name for name, info in state["bays"].items()
                   if info["status"] == f"busy (booked by {req['operator']})"]
        if busy_in:
            out.append({"operator": req["operator"], "bay": None,
                        "message": f"{req['operator']} is already working in "
                                   f"{busy_in[0]} — one operator can work "
                                   "in only one bay at a time."})
            continue
        bay, msg = assign_bay(state, req["preferred_bay"], req["operator"])
        if bay is None:
            out.append({"operator": req["operator"], "bay": None, "message": msg})
            continue
        state["bays"][bay]["status"] = f"busy (booked by {req['operator']})"
        state["ledger"].append(f"{bay} booked for {req['operator']} (arbiter).")
        out.append({"operator": req["operator"], "bay": bay, "message": msg})
    return out
