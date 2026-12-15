"""Test set for the Agent chat: does each PM / management message lead to the right action?

    python scripts/eval_chat.py [--mode new|old|both] [--cases data/evals/chat_cases.json] [--only add_people]

Each case: {"id", "text", "role": "manager"|"pm", "expect": action, "accept": [other actions also right],
"people": [names that must be in the action], "project": "text the project must contain",
"earlier": [{"from": "me"|"agent", "text": ...}], "src": "real"|"made",
"lookups": [for an answer: the first lookups, any of which is right]}.

Actions: answer (a question: lookups or a plain reply), add_people, remove_people, change_projects, new_project,
new_user, remind_people, approve_request, pm_done, my_plan, my_tasks_list, add_me, fill_my_timesheet,
management_report, undo_last_change.

new: the one-AI PM path (PM_AGENT=tools): only the AI's FIRST response is graded (an action tool, or lookups / text =
answer), so no TaskSprint data is read and nothing is changed. old: the keyword rules + intent classifier
(PM_AGENT=rules). Every case is one OpenAI call per mode (gpt-5.5 for new): a run of ~150 cases costs about $1.
The cases hold real chat messages: keep the file out of git (data/evals/ is ignored).
"""
import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.settings import settings  # noqa: E402

TODAY = date.today()
OLD_TO_ACTION = {"remove": "remove_people", "project_status": "change_projects", "remind": "remind_people",
                 "approve": "approve_request", "done": "pm_done", "plan": "my_plan", "my_tasks": "my_tasks_list",
                 "request": "add_me", "add_people": "add_people", "new_project": "new_project",
                 "new_user": "new_user"}


def earlier_messages(case, name):
    from services.teams_chat_service import ChatMessage
    out = []
    for i, e in enumerate(case.get("earlier") or []):
        sender = name if e.get("from", "me") == "me" else "Agent"
        out.append(ChatMessage(f"e{i}", datetime.combine(TODAY, datetime.min.time()), sender, e.get("text", "")))
    return out


def fake_user(case):
    name = "Sachin Ubale" if case.get("role") == "manager" else "Varad Khaire"
    return SimpleNamespace(id=60, name=name, email="asker@lstconsultancy.com")


def fake_ctx(case):
    projects = case.get("projects") or ["Protecta", "LST Activities", "NetSuite - Plaid Integration", "Presales",
                                        "AICVRanker", "Lead Forge AI", "Flatirons"]
    names = {i + 1: n for i, n in enumerate(projects)}
    manager = case.get("role") == "manager"
    return {"manager": manager, "names": names, "all_names": names, "managed": set(names),
            "own_any": set(names), "tasks": {}, "member_ids": set(), "role": "manager" if manager else "pm"}


def decide_new(case, assistant):
    """The one-AI path: the first response only."""
    from services import pm_assistant as pa
    from services.chat_context import day_context
    user, ctx = fake_user(case), fake_ctx(case)
    messages = [{"role": "system", "content": pa.system_prompt(user, ctx, TODAY, actions=True)}]
    for m, text in day_context(earlier_messages(case, user.name), per_message=1500):
        messages.append({"role": "user" if m.sender == user.name else "assistant", "content": text})
    messages.append({"role": "user", "content": case["text"][:2000]})
    msg = assistant.client.chat.completions.create(model=assistant.model, temperature=0, messages=messages,
                                                   tools=pa.TOOLS + pa.ACTION_TOOLS).choices[0].message
    calls = getattr(msg, "tool_calls", None) or []
    chosen = next((c for c in calls if c.function.name in pa.ACTION_NAMES), None)
    if chosen is None:
        return "answer", {"lookups": [c.function.name for c in calls], "text": (msg.content or "")[:200]}
    try:
        args = json.loads(chosen.function.arguments or "{}")
    except json.JSONDecodeError:
        args = {}
    return chosen.function.name, args


def decide_old(case, classifier):
    """The keyword rules + classifier, as the chat agent used them for a PM (before the assistant)."""
    from services import pm_commands as pmc
    from services.chat_allocations import classify_reply, self_request
    from services.management_report import is_report_request
    from services.pm_changes import is_undo
    text = case["text"]
    if is_undo(text):
        return "undo_last_change", {}
    if is_report_request(text):
        return "management_report", {}
    if classify_reply(text) == "my_tasks":
        return "my_tasks_list", {}
    intent = pmc.keyword_intent(text, True)
    if intent is None:
        user = fake_user(case)
        intent = classifier.classify(text, earlier_messages(case, user.name), role=case.get("role", "pm"),
                                     today=TODAY)
    name = intent.intent
    if name == "request" and not self_request(text):
        name = "answer"
    action = OLD_TO_ACTION.get(name, "answer")
    items = [{"people": intent.people, "project": intent.project or "", "task": intent.task or ""}]
    return action, {"items": items, "people": intent.people, "projects": [intent.project or ""]}


def people_of(args):
    got = list(args.get("people") or [])
    for it in args.get("items") or []:
        if isinstance(it, dict):
            got += list(it.get("people") or [])
    return [str(p).lower() for p in got]


def projects_of(args):
    got = [str(args.get("project") or "")] + [str(p) for p in args.get("projects") or []]
    for it in args.get("items") or []:
        if isinstance(it, dict):
            got.append(str(it.get("project") or ""))
    return [p.lower() for p in got if p]


def grade(case, action, args):
    """(right action, right details, note)"""
    ok_action = action == case["expect"] or action in (case.get("accept") or [])
    if not ok_action:
        return False, False, f"got {action}"
    if action != case["expect"]:
        return True, True, ""
    want_lookups = case.get("lookups") or []
    if want_lookups and not set(want_lookups) & set(args.get("lookups") or []):
        return True, False, f"lookups {args.get('lookups')} not any of {want_lookups}"
    people, projects = people_of(args), projects_of(args)
    missing = [p for p in case.get("people") or [] if not any(p.lower() in g for g in people)]
    want = (case.get("project") or "").lower()
    bad_project = want and not any(want in p or p in want for p in projects if p)
    note = (f"people {missing} not in {people}" if missing else "") + \
           (f" project '{want}' not in {projects}" if bad_project else "")
    return True, not note, note.strip()


def run(mode, cases):
    from services.chat_intent import OpenAIIntentClassifier
    from services.pm_assistant import OpenAIPmAssistant
    assistant = OpenAIPmAssistant(settings.ai.api_key, settings.ai.assistant_model)
    classifier = OpenAIIntentClassifier(settings.ai.api_key, settings.ai.extraction_model)
    rows = []
    for case in cases:
        try:
            action, args = decide_new(case, assistant) if mode == "new" else decide_old(case, classifier)
        except Exception as exc:                       # a failed call counts as wrong
            action, args = "error", {"error": str(exc)[:200]}
        ok_action, ok_all, note = grade(case, action, args)
        rows.append((case, action, args, ok_action, ok_all, note))
        print(f"  {'OK ' if ok_all else 'BAD'} {case['id']:>4} {case['expect']:<18} {action:<18} "
              f"{case['text'][:70]!r} {note}", flush=True)
    return rows


def summary(mode, rows):
    total = len(rows)
    right = sum(1 for r in rows if r[4])
    action_right = sum(1 for r in rows if r[3])
    print(f"\n== {mode}: {right}/{total} fully right ({right * 100 // max(total, 1)}%), "
          f"{action_right}/{total} right action")
    per = defaultdict(Counter)
    for case, _, _, _, ok_all, _ in rows:
        per[case["expect"]]["total"] += 1
        per[case["expect"]]["right"] += int(ok_all)
    for name in sorted(per):
        print(f"   {name:<20} {per[name]['right']:>3}/{per[name]['total']}")
    return right


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="both", choices=["new", "old", "both"])
    parser.add_argument("--cases", default=os.path.join("data", "evals", "chat_cases.json"))
    parser.add_argument("--only", default="", help="only cases expecting this action")
    parser.add_argument("--src", default="", help="only real or made cases")
    a = parser.parse_args()
    os.environ.setdefault("AUDIT_LOG", "off")
    os.environ.setdefault("OBSERVABILITY", "off")    # eval calls are not the chat's AI cost
    cases = json.load(open(a.cases, encoding="utf-8"))
    if a.only:
        cases = [c for c in cases if c["expect"] == a.only]
    if a.src:
        cases = [c for c in cases if c.get("src") == a.src]
    modes = ["old", "new"] if a.mode == "both" else [a.mode]
    results = {}
    for mode in modes:
        print(f"\n### {mode} ({len(cases)} cases)")
        results[mode] = summary(mode, run(mode, cases))
    if len(results) == 2:
        print(f"\nold {results['old']} vs new {results['new']} of {len(cases)}")


if __name__ == "__main__":
    main()
