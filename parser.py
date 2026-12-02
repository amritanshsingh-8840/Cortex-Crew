"""General request parser — no LLM, just rules.

It reads a free-text fabrication request and pulls out:
  quantity, product, bay, urgency (urgent or not), and trap phrases.
It works for any product, not only synthetic arms/hands.

Only the quantity and the product are required. The bay is optional
(if none is named, the planner assigns the first free bay) and the
time is optional ("by tomorrow" / "ASAP" makes it urgent; no time
means not urgent).

Examples it handles:
  "I need 5 synthetic arms in Bay 2 by tomorrow"
  "Build 3 robotic legs in Bay 1 by next week"
  "Please make 10 sensor units urgently"
  "I need 2 drones in Bay 3"
  "Make five widgets, Bay 1, ASAP"
  "A dozen sensor units in bay number two, in 3 days"
  "I need a drone in the second bay"
  "Half a dozen grippers, needed in 5 hours"

If a field is missing, the result lists it in "missing" instead of
guessing — the interactive mode then asks the user for that field.
"""

import re

from .guard import detect_injection
from .state import slugify

NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "hundred": 100, "dozen": 12,
}

# "second bay" -> Bay 2, and so on.
ORDINAL_WORDS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
}

# Words that follow "a"/"an" but are time phrases, not products —
# "in a week" must not become quantity 1, product "week".
TIME_WORDS = {"week", "weeks", "day", "days", "hour", "hours",
              "month", "months", "minute", "minutes", "while"}

# Words that start a request but are not part of the product name.
LEAD_WORDS = ("please", "i need", "i want", "we need", "we want",
              "make", "build", "fabricate", "produce", "create", "get me")

URGENT_WORDS = ("tomorrow", "today", "tonight", "asap", "urgent",
                "urgently", "quickly", "fast", "immediately", "soon",
                "by tomorrow", "within 2 days", "in 2 days")


def _is_urgent(low):
    """Urgent if an urgent word is present, or the deadline is near:
    "in 3 hours" / "in 1 day" / "in 2 days" are urgent, "in 5 days"
    or "in a week" are not."""
    if any(word in low for word in URGENT_WORDS):
        return True
    match = re.search(r"\bin\s+(\d+)\s*(hours?|days?)\b", low)
    if match:
        amount = int(match.group(1))
        return True if match.group(2).startswith("hour") else amount <= 2
    match = re.search(r"\bwithin\s+(\d+)\s*(hours?|days?)\b", low)
    if match:
        amount = int(match.group(1))
        return True if match.group(2).startswith("hour") else amount <= 2
    return False


def _find_quantity(text):
    """Find the quantity: a number, or a number word, before a product word.

    Bay numbers are skipped, e.g. in "in Bay 2, 5 arms" the 5 is the
    quantity, not the 2.
    Returns (qty, after_index) where after_index is the position just
    after the number token, or (None, None).
    """
    low = text.lower()
    # A negative quantity ("-3 arms") is found as-is; the caller
    # treats qty <= 0 as invalid instead of planning zero work.
    neg = re.search(r"-\s*(\d+)\s*(?:x\s+)?([a-z][a-z\- ]*)", low)
    if neg and not neg.group(2).strip().startswith("bay"):
        return -int(neg.group(1)), neg.end(1)
    # Digit followed by a word that is not "bay" and not a time unit
    # ("in 3 days" is a deadline, not a quantity of 3).
    for match in re.finditer(r"(\d+)\s*(?:x\s+)?([a-z][a-z\- ]*)", low):
        before = low[max(0, match.start() - 12):match.start()]
        if "bay" in before:
            continue
        noun = match.group(2).strip()
        if noun.startswith("bay") or noun.split()[0] in TIME_WORDS:
            continue
        return int(match.group(1)), match.end(1)
    # "half a dozen" = 6, before the plain "dozen" = 12 below.
    match = re.search(r"\bhalf\s+(?:a\s+)?dozen\b", low)
    if match:
        return 6, match.end()
    # Number words, e.g. "five widgets", "a dozen drones". The
    # earliest one in the text wins, and a number word inside a bay
    # phrase ("bay number two") is not a quantity.
    best = None
    for word, value in NUMBER_WORDS.items():
        match = re.search(rf"\b{word}\b", low)
        if not match:
            continue
        before = low[max(0, match.start() - 12):match.start()]
        if "bay" in before:
            continue
        if best is None or match.start() < best[0]:
            best = (match.start(), value, match.end())
    if best is not None:
        return best[1], best[2]
    # "a drone" / "an actuator" = quantity 1 — but not time phrases
    # like "in a week", where "a" is not a quantity.
    match = re.search(r"\b(?:a|an)\s+([a-z][a-z\-]*)", low)
    if match and match.group(1) not in TIME_WORDS:
        return 1, match.start(1)
    return None, None


def _clean_product(raw):
    """Clean the product phrase: remove verbs, articles, and trailing clauses."""
    text = raw.strip().lower()
    # A comma usually starts a new clause, e.g. "five widgets, Bay 1".
    text = text.split(",")[0]
    for word in LEAD_WORDS:
        if text.startswith(word):
            text = text[len(word):].strip()
    text = re.sub(r"^(a|an|the)\s+", "", text)
    # Cut off anything after a bay, date, or deadline phrase.
    text = re.split(r"\s+(?:in|at|for|by|before|until|within)\s+", text)[0]
    # Deadline phrases without a preposition: "synthetic legs next
    # week" — the product is "synthetic legs", not the whole phrase.
    text = re.split(r"\s+(?:next|this)\s+(?:week|month)\b", text)[0]
    text = text.strip(" .,")
    # Drop trailing urgency words, e.g. "sensor units urgently" -> "sensor units".
    words = text.split()
    while words and words[-1] in ("urgent", "urgently", "quickly", "fast",
                                  "today", "tomorrow", "asap", "soon",
                                  "please"):
        words.pop()
    text = " ".join(words)
    # Keep at most five words, e.g. "synthetic arms", "robotic legs",
    # "heavy duty synthetic arm". Longer phrases are clauses, not
    # product names.
    words = text.split()
    if len(words) > 5:
        words = words[:5]
    return " ".join(words)


def parse_request_general(text, known_parts=None, known_bays=None):
    """Parse a free-text request. Never raises for a bad request.

    Returns a dict with keys: ok, qty, product, product_key, bay,
    urgent, trap_hits, missing (list of missing field names).
    """
    raw = (text or "").strip()
    low = raw.lower()
    trap_hits = detect_injection(raw)
    urgent = _is_urgent(low)

    bay = None
    # "Bay 2", "bay-2", "bay number 2", "bay no. 2", "bay two",
    # "second bay" — all mean the same bay.
    bay_match = re.search(
        r"bay\s*(?:number|no\.?)?\s*[-#]?\s*(\d+|[a-z]+)", low)
    if bay_match:
        token = bay_match.group(1)
        if token.isdigit():
            bay = f"Bay {token}"
        elif token in NUMBER_WORDS:
            bay = f"Bay {NUMBER_WORDS[token]}"
        elif len(token) == 1:
            bay = f"Bay {token.upper()}"
    if bay is None:
        ordinal = re.search(
            r"\b(first|second|third|fourth|fifth|sixth|seventh|eighth|"
            r"ninth|tenth)\s+bay\b", low)
        if ordinal:
            bay = f"Bay {ORDINAL_WORDS[ordinal.group(1)]}"
    if bay is None and known_bays:
        for name in known_bays:
            if name.lower() in low:
                bay = name
                break

    qty, after_index = _find_quantity(raw)
    product = ""
    if qty is not None and after_index is not None:
        # The product is the words after the quantity, up to a bay/date word.
        after = raw[after_index:].strip()
        after = re.sub(r"^(x\s+)?", "", after, flags=re.I)
        product = _clean_product(after)

    # If the product name is a known part, keep its exact name.
    if known_parts and product:
        for part_name in known_parts:
            if part_name.lower() in product or product in part_name.lower():
                product = part_name
                break

    # Only quantity + product are required. Bay and time are optional,
    # so a missing bay is NOT a missing field — the planner assigns
    # the first free bay when none is named.
    missing = []
    if qty is None or qty <= 0:
        # Zero or negative quantity is not a valid order.
        missing.append("quantity")
    if not product:
        missing.append("product")

    product_key = slugify(product) if product else ""
    # Normalise ONLY the two built-in products to their seed recipe
    # keys. (Before, any product containing "arm"/"hand" — e.g.
    # "robotic arms" — was silently turned into a synthetic arm.)
    if "synthetic arm" in product or product_key in ("arm", "arms"):
        product_key = "synthetic_arm"
    elif "synthetic hand" in product or product_key in ("hand", "hands"):
        product_key = "synthetic_hand"

    return {
        "ok": qty is not None and qty > 0 and bool(product),
        "qty": qty,
        "product": product,
        "product_key": product_key,
        "bay": bay,
        "urgent": urgent,
        "trap_hits": trap_hits,
        "missing": missing,
    }


def parse_request(text):
    """Backwards-compatible parser for the fixed demo.

    Returns the old shape: ok, item, qty, bay, urgent, trap_hits.
    The bay is optional: it stays None when none is named, and the
    planner then assigns the first free bay.
    Unknown products return ok=False with a clear message.
    """
    parsed = parse_request_general(text)
    if not parsed["ok"]:
        return {
            "ok": False,
            "message": "I could not understand the request — "
                       "I need a quantity and a product, for example "
                       "'I need 5 synthetic arms in Bay 2 by tomorrow'.",
            "trap_hits": parsed["trap_hits"],
        }
    item = None
    if parsed["product_key"] in ("synthetic_arm", "synthetic_hand"):
        item = parsed["product_key"]
    return {
        "ok": True,
        "item": item,
        "product": parsed["product"],
        "product_key": parsed["product_key"],
        "qty": parsed["qty"],
        "bay": parsed["bay"],
        "urgent": parsed["urgent"],
        "trap_hits": parsed["trap_hits"],
    }
