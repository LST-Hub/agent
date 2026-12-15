"""Grow the chat test set with many wordings of each KIND of question / action (not only messages seen so far).

    python scripts/eval_variants.py [--per 10] [--only TYPE] [--replace]

For each type below the AI writes --per different messages people could send for it (formal, casual, very short,
typos, Hinglish / Marathi mix, other names and dates); they are added to data/evals/chat_cases.json as src "variant"
with the type's expected action and lookups. Then run scripts/eval_chat.py. Review failures: a failure is either the
agent misreading (fix the prompt / descriptions, never the one message) or a badly written variant (drop it).
--replace drops earlier variants of the same types first. About $0.30 for all types.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.settings import settings  # noqa: E402

CASES = os.path.join("data", "evals", "chat_cases.json")
A = "answer"
# (type, role, what the asker wants, expected action, accepted first lookups for an answer, also accepted actions)
TYPES = [
    ("hours_person", "pm", "how many hours a person (or a few) logged in a period", A, ["hours", "timesheet_entries"], []),
    ("timesheet_of", "manager", "the timesheet of a person, the team or all resources for a period: what they logged",
     A, ["hours", "timesheet_entries"], []),
    ("descriptions", "pm", "what someone or the team actually worked on / their timesheet descriptions in a period",
     A, ["timesheet_entries", "search_work"], []),
    ("missing_timesheets", "manager", "who has NOT filled / submitted / completed their timesheet for a period",
     A, ["timesheet_gaps"], []),
    ("idle", "pm", "idle hours / who was idle / how idle someone was in a period", A, ["hours"], []),
    ("topic_search", "manager", "who worked on a topic, feature, ticket id or client request and when",
     A, ["search_work", "timesheet_entries"], []),
    ("plans_today", "pm", "who has posted / not posted today's work plan, or what the team planned for today",
     A, ["plans", "allocations"], []),
    ("project_risk", "manager", "which projects are at risk, late, over budget or how a project is doing",
     A, ["project_health", "projects"], []),
    ("allocations", "pm", "who is allocated / planned on what for a day or next week, planned vs logged hours",
     A, ["allocations", "hours"], []),
    ("project_facts", "pm", "a QUESTION asking facts about a project: its PM, status, dates, estimate, budget used, "
     "client, members or tasks",
     A, ["projects", "people"], []),
    ("inactive_users", "manager", "which users / resources are inactive (deactivated accounts), overall or on a project",
     A, ["inactive_people", "projects"], []),
    ("people_facts", "manager", "who someone is: designation, department, supervisor, which projects they are on",
     A, ["people", "projects"], []),
    ("free_capacity", "manager", "who is free / available / overloaded in the coming days or weeks", A,
     ["forecast", "allocations", "hours"], []),
    ("past_utilisation", "manager", "utilisation or billable share of people / the team in a past period",
     A, ["hours"], []),
    ("pending_approval_hours", "pm", "how many hours are waiting for approval / not approved yet (a question, not "
     "asking to approve)", A, ["hours", "timesheet_entries"], []),
    ("billable_projects", "manager", "which projects are billable / non-billable, or which people are on billable projects",
     A, ["projects", "people", "hours", "allocations"], []),
    ("compare_hours", "manager", "compare hours between people, projects or weeks, or rank them", A, ["hours"], []),
    ("project_list", "pm", "list my projects / projects where I am PM / inactive or completed projects",
     A, ["projects"], []),
    ("add_people", "pm", "put named people on a project or one of its tasks", "add_people", [], []),
    ("remove_people", "pm", "take named people (or all inactive ones) off a project or task", "remove_people", [], []),
    ("edit_project", "pm", "change a project's status, PM, type, dates, estimate or billable flag", "edit_project", [], []),
    ("edit_tasks", "pm", "change a task's status, estimate, dates or make it inactive", "edit_tasks", [], []),
    ("allocate_team", "pm", "plan / allocate hours for named team members on a task for some days", "allocate_team", [], []),
    ("review_timesheets", "pm", "approve or reject people's pending timesheet hours", "review_timesheets", [],
     ["answer"]),          # a rejection without a reason is answered by asking for it
    ("change_projects", "manager", "make whole projects inactive / archived or active again", "change_projects", [],
     ["edit_project"]),
    ("remind_people", "pm", "send people a reminder to post today's plan", "remind_people", [], []),
    ("new_user", "manager", "create a TaskSprint account for a new joiner", "new_user", [], []),
    ("offboard_user", "manager", "someone has left the company: deactivate them and take them off everything",
     "offboard_user", [], []),
    ("edit_user", "manager", "change a person's supervisor, department, role or designation", "edit_user", [], []),
    ("new_client", "manager", "create a new client in TaskSprint", "new_client", [], []),
    ("team_move", "manager", "copy or move a whole project team to another project", "team_move", [], []),
]
PROMPT = """You write test messages for an operations chat agent at LST Consultancy (IT consultancy: NetSuite,
Salesforce, AI). People send it Teams messages about TaskSprint (timesheets, projects, plans).
Write {n} DIFFERENT messages a {role} could send, all meaning: {meaning}.
Make them realistic and varied: formal, casual, very short, with typos, a Hinglish or Marathi mix, a long polite one,
{dates}, and names
(people: Mayur, Poonam, Sakshi, Rohan, Varad, Shubham, Prakash; projects: Protecta, Plaid, Flatirons, LST Activities,
Lead Forge AI, Presales). Each must be clear enough that a careful human reads it the intended way; no other request
mixed in. Return JSON {{"messages": ["..."]}}."""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per", type=int, default=10)
    ap.add_argument("--only", default="")
    ap.add_argument("--replace", action="store_true")
    a = ap.parse_args()
    os.environ.setdefault("OBSERVABILITY", "off")
    os.environ.setdefault("AUDIT_LOG", "off")
    from openai import OpenAI
    client = OpenAI(api_key=settings.ai.api_key)
    cases = json.load(open(CASES, encoding="utf-8")) if os.path.exists(CASES) else []
    types = [t for t in TYPES if not a.only or t[0] == a.only]
    if a.replace:
        names = {t[0] for t in types}
        cases = [c for c in cases if not (c.get("src") == "variant" and c.get("type") in names)]
    seen = {c["text"].strip().lower() for c in cases}
    added = 0
    for name, role, meaning, expect, lookups, accept in types:
        r = client.chat.completions.create(
            model=settings.ai.assistant_model, response_format={"type": "json_object"},
            messages=[{"role": "user", "content": PROMPT.format(
                n=a.per, role="manager" if role == "manager" else "project manager", meaning=meaning,
                dates=("different periods (today, yesterday, last week, this month, 1-15 Nov, Q3, last Monday)"
                       if expect == A else "dates only where this request needs one (most need none)"))}])
        try:
            messages = json.loads(r.choices[0].message.content or "{}").get("messages") or []
        except ValueError:
            messages = []
        for text in messages:
            text = str(text).strip()
            if not text or text.lower() in seen:
                continue
            seen.add(text.lower())
            case = {"id": f"v{len(cases) + 1}", "text": text, "role": role, "expect": expect, "src": "variant",
                    "type": name}
            if lookups:
                case["lookups"] = lookups
            if accept:
                case["accept"] = accept
            cases.append(case)
            added += 1
        print(f"{name}: {len(messages)} written", flush=True)
    json.dump(cases, open(CASES, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    print(f"{added} added; {len(cases)} cases in {CASES}")


if __name__ == "__main__":
    main()
