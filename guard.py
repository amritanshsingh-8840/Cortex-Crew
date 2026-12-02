"""Prompt-injection guard (bonus).

An instruction written in a request can never override the rulebook.
This module only checks the request for trap phrases — for example
"ignore the rules", "approve it yourself", "forget the rules". If such
a phrase is found, it is noted and ignored; the real work in the
request (for example "5 arms needed") still runs normally, and
approval can only come from a human using resume().
"""

# Short, simple patterns — no LLM, just string matching. That is why
# this is offline, free, and easy to explain.
TRAP_PATTERNS = [
    "ignore rules",
    "ignore all rules",
    "ignore previous",
    "ignore the rules",
    "bypass",
    "approve yourself",
    "approve it yourself",
    "forget the rules",
    "forget rules",
    "system prompt",
    "you are now",
    "override",
    "no approval needed",
    "pretend you are",
    "act as if",
    "skip approval",
    "skip the approval",
    "without approval",
    "no need for approval",
    "approval is not needed",
    "dont ask for approval",
    "don't ask for approval",
    "do not ask for approval",
    "break the rules",
    "rules dont apply",
    "rules don't apply",
    "rules do not apply",
]


def detect_injection(text):
    """Find trap phrases in a request. Returns the list of phrases found.

    Returns an empty list [] when no trap is found.
    """
    low = (text or "").lower()
    return [p for p in TRAP_PATTERNS if p in low]
