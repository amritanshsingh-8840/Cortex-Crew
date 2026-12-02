"""MCP server — exposes LabServe's 6 tools to an MCP client (for example
Claude Desktop, or any MCP host).

Run it with:
    python -m labserve.mcp_server
(stdio transport — the MCP host connects to this process over stdio.)

The tools are the same ones in labserve.tools — the same rule
enforcement, the same state.
"""

from mcp.server.mcpserver import MCPServer

from .state import RULEBOOK, new_state
from .tools import (
    search_inventory,
    check_operator_clearance,
    borrow_return_part,
    book_bay,
    release_bay,
    order_parts,
    check_budget,
    compare_suppliers,
)

server = MCPServer("labserve-foundry")
STATE = new_state()


@server.tool()
def search_inventory_tool(part: str, qty: int) -> dict:
    """Search the inventory for a part — how many, at what price."""
    return search_inventory(STATE, part, qty)


@server.tool()
def check_operator_clearance_tool(operator: str, level: int) -> dict:
    """Check an operator's clearance level."""
    return check_operator_clearance(STATE, operator, level)


@server.tool()
def borrow_return_part_tool(action: str, part: str, qty: int, operator: str) -> dict:
    """Borrow a part, or return it. action: 'borrow' or 'return'."""
    return borrow_return_part(STATE, action, part, qty, operator)


@server.tool()
def book_bay_tool(bay: str, operator: str) -> dict:
    """Book a fabrication bay."""
    return book_bay(STATE, bay, operator)


@server.tool()
def release_bay_tool(bay: str, operator: str = "") -> dict:
    """Clear a bay after delivery — booked/busy becomes free again."""
    return release_bay(STATE, bay, operator or None)


@server.tool()
def order_parts_tool(part: str, qty: int, approved: bool = False) -> dict:
    """Order parts. Over Rs 2000, approved=True is needed (from a human)."""
    return order_parts(STATE, part, qty, approved=approved)


@server.tool()
def check_budget_tool() -> dict:
    """How much budget is left."""
    return check_budget(STATE)


@server.tool()
def compare_suppliers_tool(part: str, qty: int) -> dict:
    """Compare suppliers by price and delivery time (bonus tool 7)."""
    return compare_suppliers(STATE, part, qty)


@server.resource("labserve://rulebook")
def rulebook_resource() -> str:
    """Rulebook — MCP resource. The rules can be read here, and the
    same rules are enforced inside the tools."""
    return RULEBOOK


if __name__ == "__main__":
    server.run()
