"""
Summaries for PMs / management (the 11:00 plan check, the weekly ops summary) in Teams instead of email.

SUMMARY_VIA:
  teams (default)  Teams only (TEAMS_SEND_VIA decides: the LST Ops app, and with user / auto the signed-in
                   account); email only for people Teams could not reach, and only with EMAIL_FALLBACK=on.
  email            email only (as before).
  both             Teams and email.

Teams test mode (TEAMS_DM_TEST_RECIPIENT): the Teams copy goes only to the test recipient (with
EMAIL_FALLBACK=on the real recipients keep getting the email meanwhile).

The summary is written once as simple markdown ("**bold**" lines, "- " bullets, | tables |): the app gets an
Adaptive Card (long tables fold behind Show all), the signed-in account's chat gets the same as plain HTML.
"""

import html
import logging
import os
from typing import Callable, Dict, List, Optional, Sequence

from services import teams_cards

logger = logging.getLogger(__name__)

MAX_HTML_ROWS = 40          # rows per table in the signed-in account's chat (Teams messages have a size limit)


def summary_via() -> str:
    via = (os.getenv("SUMMARY_VIA") or "teams").strip().lower()
    return via if via in ("teams", "email", "both") else "teams"


def markdown_table(header: Sequence[str], rows: Sequence[Sequence]) -> str:
    def cell(v) -> str:
        return str(v if v is not None else "").replace("|", "/").replace("\n", " ")
    lines = ["| " + " | ".join(cell(h) for h in header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(cell(v) for v in r) + " |" for r in rows]
    return "\n".join(lines)


def _inline(text: str) -> str:
    """Escape, then **bold** -> <b>."""
    parts = html.escape(text).split("**")
    return "".join(f"<b>{p}</b>" if i % 2 else p for i, p in enumerate(parts))


def to_html(title: str, markdown: str) -> str:
    """The summary as simple HTML for a Teams chat message (tables cut at MAX_HTML_ROWS)."""
    out = [f"<p><b>{html.escape(title)}</b></p>"]
    for block in teams_cards.answer_blocks(markdown):
        if block[0] == "text":
            line = block[1]
            bullet = line[2:] if line.startswith(("- ", "* ", "• ")) else None
            out.append(f"<p>• {_inline(bullet)}</p>" if bullet is not None else f"<p>{_inline(line)}</p>")
        else:
            header, rows = block[1], block[2]
            shown = rows[:MAX_HTML_ROWS]
            out.append("<table><tr>" + "".join(f"<th>{_inline(h)}</th>" for h in header) + "</tr>" +
                       "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in shown) +
                       "</table>")
            if len(rows) > len(shown):
                out.append(f"<p><i>… and {len(rows) - len(shown)} more (see the email or ask me).</i></p>")
    return "".join(out)


def to_card(title: str, markdown: str) -> Dict:
    """The summary as an Adaptive Card: the title, then the answer card's body (tables, folded long lists)."""
    body = [teams_cards.text(title, weight="Bolder", size="Medium")]
    full = teams_cards.answer_card(markdown)
    if full is not None:
        body += full["body"]
    else:
        body += [teams_cards.text(line.replace("**", "")) for kind, *rest in teams_cards.answer_blocks(markdown)
                 for line in ([rest[0]] if kind == "text" else [])]
    return teams_cards.card(body, version=teams_cards.TABLE_VERSION)


def send_to_teams(recipients: Sequence[str], title: str, markdown: str,
                  sender_factory: Optional[Callable] = None, store_factory: Optional[Callable] = None) -> List[str]:
    """Send the summary in Teams; returns the recipients it reached."""
    if not recipients:
        return []
    if store_factory is None:
        from database.agent_store import get_agent_session as store_factory
    if sender_factory is None:
        from services.teams_bot import make_sender
        sender_factory = make_sender
    fallback_html, card = to_html(title, markdown), to_card(title, markdown)
    reached = []
    store = store_factory()
    try:
        try:
            sender = sender_factory(store)
        except Exception as exc:                       # no Teams login / app: email below
            logger.warning(f"Summary '{title}': Teams not available ({exc}); email instead.")
            return []
        for email in recipients:
            try:
                result = (sender.send_card(email, card, fallback_html) if hasattr(sender, "send_card")
                          else sender.send(email, fallback_html))
                if result.ok:
                    reached.append(email)
                else:
                    logger.warning(f"Summary '{title}' to {email} in Teams failed: {getattr(result, 'error', '')}")
            except Exception as exc:
                logger.warning(f"Summary '{title}' to {email} in Teams failed: {exc}")
    finally:
        store.close()
    return reached


def deliver(recipients: Sequence[str], title: str, markdown: str, email_subject: str, email_html: str,
            send_email: Callable[..., bool], via: Optional[str] = None, test_recipient: Optional[str] = None,
            teams: Optional[Callable] = None, fallback: Optional[bool] = None) -> Dict:
    """Send a summary by SUMMARY_VIA. Returns {"teams": [...], "email": [...]} (who got it how).
    Raises RuntimeError when the email that had to go out failed."""
    recipients = [r.strip() for r in recipients if r and r.strip()]
    via = via or summary_via()
    test_to = (test_recipient if test_recipient is not None
               else (os.getenv("TEAMS_DM_TEST_RECIPIENT") or "")).strip()
    teams = teams or send_to_teams
    if fallback is None:
        from services.teams_bot import email_fallback
        fallback = email_fallback()
    in_teams: List[str] = []
    email_to: List[str] = list(recipients) if via in ("email", "both") else []
    if via in ("teams", "both") and recipients:
        if test_to:
            in_teams = teams([test_to], f"[TEST, meant for {', '.join(recipients)}] {title}", markdown)
            if via == "teams" and fallback:
                email_to = list(recipients)            # test mode: the real people keep the email
        else:
            in_teams = teams(recipients, title, markdown)
            if via == "teams":
                missed = [r for r in recipients if r not in in_teams]
                email_to = missed if fallback else []
                if missed and not fallback:
                    logger.warning(f"Summary '{title}' not delivered in Teams to {', '.join(missed)} "
                                   "(EMAIL_FALLBACK off).")
    if email_to and not send_email(to_email=email_to, subject=email_subject, body=email_html, is_html=True):
        raise RuntimeError(f"Failed to email '{email_subject}'")
    logger.info(f"Summary '{title}': Teams {', '.join(in_teams) or '-'}; email {', '.join(email_to) or '-'}.")
    return {"teams": in_teams, "email": email_to}
