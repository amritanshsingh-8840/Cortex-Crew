"""LabServe — AI planner/manager for the 2049 Foundry (Robomania '26 Synapse).

Raw request -> rule-checked execution plan. Core requirements
(from the problem statement):
  1. MCP server, at least 6 tools (+ compare_suppliers as a bonus tool)
  2. Rule enforcement inside the tools (refusal + reason) + rulebook resource
  3. LangGraph planner + executor, replanning after a refusal
  4. Human approval for any purchase over Rs 2000
  5. Checkpointing — the state is saved while waiting for approval,
     and resume continues from the same step
  6. Honest feasibility — a request that cannot be fulfilled gets a
     detailed reason
Bonus: cost-aware supplier choice, prompt-injection guard, dynamic
recovery (retry), multi-agent Bay Arbiter.
User-input-first mode: labserve.interactive — first take all data from
the user (or a JSON file), then run the planner on that data.
"""

from .state import RULEBOOK, SUPPLIERS, new_state, APPROVAL_LIMIT
from .tools import (
    search_inventory,
    check_operator_clearance,
    borrow_return_part,
    book_bay,
    order_parts,
    check_budget,
    choose_supplier,
    compare_suppliers,
)

__all__ = [
    "new_state",
    "APPROVAL_LIMIT",
    "RULEBOOK",
    "SUPPLIERS",
    "search_inventory",
    "check_operator_clearance",
    "borrow_return_part",
    "book_bay",
    "order_parts",
    "check_budget",
    "choose_supplier",
    "compare_suppliers",
]
