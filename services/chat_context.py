"""
Earlier chat messages given to the AI as context: the whole day's conversation (the person's and the agent's
messages since midnight), newest kept first when a long day goes over the size limit, so one busy day cannot
make each AI call slow or expensive.
"""

import re
from typing import List, Sequence, Tuple

PER_MESSAGE = 800        # characters of one message
DAY_BUDGET = 24000       # characters of all earlier messages together (about 6,000 tokens)


def plain(text: str) -> str:
    """Agent replies are Teams HTML: keep the words. A card button / form submit reads as what was pressed."""
    from services import teams_cards
    value = teams_cards.parse(text)
    if value is not None:
        return teams_cards.describe(value)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def day_context(messages: Sequence, per_message: int = PER_MESSAGE, budget: int = DAY_BUDGET) -> List[Tuple[object, str]]:
    """[(message, its text for the prompt)] oldest first: as many of the latest messages as fit in the budget."""
    out, used = [], 0
    for m in reversed(list(messages)):
        text = plain(getattr(m, "text", ""))[:per_message]
        if not text:
            continue
        if used + len(text) > budget and out:
            break
        out.append((m, text))
        used += len(text)
    return list(reversed(out))
