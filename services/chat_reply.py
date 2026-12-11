"""
Natural replies in the Agent chat for messages that are not a plan, "yes"/"no", "my tasks" or a request:
greetings, thanks, questions and anything else. The AI writes the words, but only from the facts the
code passes in (the person's projects and tasks, the plan waiting for yes, what PMs were asked today),
so it never invents names, hours or promises. Plan summaries and confirmations stay fixed text.
If the AI is not available the caller falls back to fixed text.
"""

import html
import re
import json
import logging
from typing import Dict, Sequence

logger = logging.getLogger(__name__)

MAX_REPLY_CHARS = 1200

SYSTEM_PROMPT = """You are "Agent", the operations assistant of LST Consultancy, chatting with an employee in Microsoft Teams.

What you can do for the employee:
- Save their work plan for TODAY in TaskSprint (the company's project tool). They post it one line per task in the format
  "Project - Task - Hours" (e.g. "LST AI Agent - Development - 3h"), you show what you read, and it is saved only after
  they reply "yes" ("no" drops it; a new message corrects it).
- Show their exact project and task names when they send "my tasks".
- Ask their project manager (PM) to add them to a project or task, or to create a task, when needed
  ("add me to <project> - <task>").
If the FACTS say role is "pm" or "manager", they can also send team commands: "team today", "who hasn't posted",
"remind <names>" / "remind everyone who hasn't posted", "done" (after adding someone in TaskSprint), "project health",
"hours on <project> this week". Mention these when a PM asks what they can do.
- Fill in and submit their day's timesheet when they send "timesheet" (only if it is switched on for them).
What you cannot do: change or delete saved allocations, plan other days than today, or answer questions outside work
planning (politely say so and point to their PM or the operations team).

How to answer:
- Reply to the employee's LAST message, in the same language style (English, or Hindi/Marathi mixed in if they used it).
- Short and friendly, like a helpful colleague: 1-3 sentences, at most 80 words. Vary your wording; do not start with
  "Hi" or their name (a greeting line is added for you).
- Use ONLY the FACTS given. Never invent projects, tasks, hours, people or things you did. If you do not know, say so.
- When they seem unsure what to post, show the format and suggest sending "my tasks".
- Never tell them to log or plan work under a different task than the one they mean. If the task they mean is in
  "other_tasks_in_my_projects_i_am_not_on", say it exists and that they are not on it yet, and tell them to send
  "add me to <project> - <task>" so you ask the PM. If it is nowhere in the FACTS, say you could not find it and
  suggest the same message so the PM can add or create it.
- Plain text only: no markdown, no bullet symbols, no emojis except at most one."""


def facts_text(facts: Dict) -> str:
    return json.dumps(facts, ensure_ascii=False, indent=1, default=str)[:6000]


def build_prompt(text: str, context: Sequence, facts: Dict) -> str:
    from services.chat_context import day_context
    lines = [f"{m.sender}: {text}" for m, text in day_context(context, per_message=400)]
    earlier = ("EARLIER MESSAGES TODAY:\n" + "\n".join(lines) + "\n\n") if lines else ""
    return f"FACTS:\n{facts_text(facts)}\n\n{earlier}LAST MESSAGE FROM THE EMPLOYEE:\n{text[:2000]}"


def to_html(text: str) -> str:
    """Plain text from the model -> Teams HTML (escaped, line breaks kept)."""
    raw = (text or "").strip()
    # the greeting line is added by the agent: drop the model's own "Hey Sachin!" / "Hi there," at the start
    raw = re.sub(r"^(?:hey|hi|hello|hii+|namaste|good\s+(?:morning|afternoon|evening))\b[^.!?,\n]{0,25}[!,.]\s*",
                 "", raw, flags=re.I).strip() or raw
    raw = raw[:1].upper() + raw[1:]
    clean = html.escape(raw[:MAX_REPLY_CHARS], quote=False)
    return "<p>" + "<br>".join(line for line in clean.splitlines() if line.strip()) + "</p>" if clean else ""


class OpenAIReplyWriter:
    def __init__(self, api_key: str, model: str, client=None):
        if client is None:
            if not api_key:
                raise ValueError("OPENAI_API_KEY must be set to answer chat messages")
            from openai import OpenAI
            from services.observability import tracked
            client = tracked(OpenAI(api_key=api_key), "chat_reply")
        self.client, self.model = client, model

    def write(self, text: str, context: Sequence, facts: Dict) -> str:
        """HTML reply, or "" when the model gave nothing usable."""
        response = self.client.chat.completions.create(
            model=self.model,
            temperature=0.7,     # varied wording; the facts keep it accurate
            max_tokens=300,
            messages=[{"role": "system", "content": SYSTEM_PROMPT},
                      {"role": "user", "content": build_prompt(text, context, facts)}],
        )
        return to_html(response.choices[0].message.content or "")
