# LST Operations Agent

Python batch agent for LST Consultancy operations. It reads the PM tool **TaskSprint**
(MySQL, read-only) and a Teams allocation chat, and emails reports to PMs. It runs on a VPS
with docker compose; host cron starts each command. Agent state (follow-ups, Teams plans,
Teams login) lives in its own PostgreSQL `agent-db`.

## Commands (`python main.py <command>`)
| Command | What it does |
|---|---|
| `project-health [--dry-run]` | Delivery risk and data-quality flags per project, emailed to PM_EMAIL |
| `daily-ops [--dry-run]` | Overtime, over-planning, plan vs logged, missing tickets, short descriptions |
| `followups [--dry-run]`, `followups-list`, `followups-close <id> [note]` | Per-PM follow-up emails, reminders, escalation |
| `forecast [--dry-run]` | 15 working days of capacity vs confirmed and projected demand |
| `forecast-skills-template`, `forecast-skills-import <csv> [--practice NAME]` | Skill sheet for the forecast |
| `teams-allocations [--sample FILE] [--no-save]` | Read the Teams chat, extract plans with OpenAI, save to agent-db |
| `teams-plan-check [--dry-run] [--dm-to EMAIL]` | 11:00 check: who has not posted today's plan; Teams reminders; summary email. Posted = a plan in the person's 1:1 chat with the agent (also before their yes; agent-db `chat_allocation_messages`) or a TaskSprint allocation; the Teams allocation group is read only with `TEAMS_GROUP_PLANS=on` (default off; the reminder then says to post in the group, otherwise to send it in the LST Ops chat) |
| `teams-bot [--status]`, `teams-app-package [--out FILE] [--version X.Y.Z]` | The **LST Ops Teams app** (bot, `bot_server/`, `services/teams_bot.py`): Teams pushes each 1:1 message to `https://BOT_HOST/api/messages` (token checked; our tenant, 1:1 only), the same chat agent answers at once (plans, yes/no, my tasks, PM questions; `CHAT_ALLOCATION_USERS` only, others get "not switched on"); installs are kept in agent-db `bot_conversations`, messages in `bot_messages`. **Menu** (`services/bot_menu.py`): on install, and when the person sends **menu** / **help** / **commands** in the app, a card with buttons for their role (team member: my tasks, timesheet, my timesheet; PM: team today, pending approvals, timesheet gaps, idle, project health, plus new project / new user for `CHAT_CHANGE_PM_IDS`; management: management report, portfolio health, gaps, approvals, idle, team today, new user) and **Open TaskSprint** (`TASKSPRINT_URL`); a button sends the command as the person's own message (imBack). Every app reply carries 3 quick-reply buttons for the role, the last one Menu (`BOT_SUGGESTIONS=off` turns them off; Teams shows at most 3 and hides "View prompts" while they are there). Teams' "View prompts" list (manifest) is the same for everyone. `TEAMS_SEND_VIA`: `user` (default, signed-in account), `auto` (the app for people who installed it, else the signed-in account), `bot` (app only). People install the zip from `teams-app-package` themselves. In the app replies can be Adaptive Cards (`services/teams_cards.py`): the timesheet is a form (hours, description, ticket per line; Submit / Cancel), a plan gets Save / Cancel buttons, a PM request comes as a card with **Add them** / **I've done it** (only for `CHAT_CHANGE_PM_IDS` PMs who installed the app) **new project** is a form (client, PM, billable, type, dates, estimate, members, tasks; Check details -> Create project) and **new user** is a form (Check details -> Create user); **my tasks** and PM answers with numbers per person / project / day come as tables (PM answers are a table in the signed-in account's chat too); a pressed button reaches the agent as a marked message (`[[card]]` + JSON) and is handled without the AI; the signed-in account's chat keeps text. Runs as the `bot` service (`docker-compose.bot.yml`); `--status` lists who installed it |
| `teams-signin [--status] [--send-only]`, `teams-signout` | Account the Teams reminders are sent from (device code sign-in; asks for Chat.Read too) |
| `chat-allocations [--dry-run \| --watch]` | Plans posted in 1:1 chats with the agent (`CHAT_ALLOCATION_USERS` only): answers what it read, saves to TaskSprint (API) only after the person replies yes (no = drop, new plan = replace); asks the PM (Teams, test mode applies) when the person is not on the project/task or the task does not exist; "my tasks" lists exact names; **my timesheet** [yesterday / last week / this month / Monday / 16 Dec; default this week] shows the sender's own TaskSprint entries (day, project - task, hours, status incl. Rejected, description; one row per day for long periods; totals and working days with nothing logged; read only, `services/my_timesheet.py`; "timesheet" / "fill my timesheet" still fill it in); other messages get AI answers written from facts. PMs (PM of an active project; `CHAT_MANAGER_IDS` = all projects) can ask anything about hours, descriptions, idle time, timesheet gaps, plans, allocations, projects (estimate, dates, members, tasks), people and the forecast in their own words; every message from them goes there except their own plan, my tasks, remind, done: the AI picks read-only lookups and the code limits them to the PM's projects and members (`services/pm_assistant.py`); remind and done stay fixed commands (`services/pm_commands.py`, also the fallback when OpenAI fails). A PM in `CHAT_CHANGE_PM_IDS` replies **add** (or **add Sachin**) to a request and the agent makes that change in TaskSprint and tells the person; **new project** <name> starts a form (client, PM, billable, type, dates, estimate, members, each task with who works on it), matched with TaskSprint and created after the PM's yes (`services/pm_changes.py`, agent-db `chat_project_drafts`). The same PMs and management (`CHAT_MANAGER_IDS`) can send **new user** (or "add a new employee Rohan Patil ..."): a form (name, email, designation, role, department, supervisor, type, hiring date, billable; Key: value lines in the signed-in account's chat), checked against TaskSprint (email free, known role / department / supervisor), and after **Create user** / a clear yes created with TaskSprint's own invite (`POST /users/invite`), which emails the person a sign-up link and puts them on Idle and Leave; PMs may only give the Employee or Project Manager role, management any (`services/user_changes.py`, agent-db `chat_user_drafts`; no undo: make the user inactive in TaskSprint). The same PMs can send **add** <people> to <project> [- <task>] ("Hi please add Sakshi and Shubham to Plaid"; also without a request from the agent), shown first and done after **yes**, undo takes them off again; and **remove** <person> from <project> [- <task>] (also **everyone** / **all inactive**, several projects in one line or one per line): the agent shows what changes (the project's tasks too) and does it after **yes** (own projects; management any; never the project's PM; agent-db `chat_pending_changes`). They can **edit** a project's fields in their own words ("set Plaid to In Progress", "make Varad the PM of Lead Forge", "Protecta is T&M now", "push the end date to 31 Jan"): status, priority, PM, project type, name, dates, estimated hours, billable, ticket, description (not the client: TaskSprint keeps it); old -> new shown, done after **yes**, undo puts the old values back (`services/project_edits.py`; management: any project, a `CHAT_CHANGE_PM_IDS` PM: own; a Completed project is hidden from the TaskSprint timesheet and the agent warns about it). They can **edit tasks** of a project (status, priority, type, name, dates, estimate, billable, active; several at once; Completed makes TaskSprint email the people on it), **allocate** work for their members ("allocate Mayur 4h on Protecta - Testing tomorrow", ranges of working days; the person must be on the task; TaskSprint emails them; undo deletes exactly those rows) and **approve / reject** Pending timesheets on their projects (filters: people, projects, dates, waiting longer than N days; their own entries left out; a rejection needs the reason; TaskSprint shows the agent account as approver; never undone from the chat: the person retracts). Same rule for all: management any project, a `CHAT_CHANGE_PM_IDS` PM their own; shown first, done after **yes**. Management (`CHAT_MANAGER_IDS`) can **edit a person** (supervisor, department, role, designation, name, type, hiring date, billable, can be PM / supervisor, active again; not the email; `services/user_edits.py`; undo puts the old values back) and **offboard a leaver** (account inactive, off every project and task, allocations after the last day deleted; refused while they are PM of an open project; their reports and waiting timesheets named; undo makes the account active and puts them back, deleted allocations do not come back). PMs (own projects) and management can **copy or move a team** between projects ("copy Protecta's team to Protecta Phase 2", "move everyone from Plaid to Flatirons", named people, optionally onto a task of the new project; move takes them off the old project and its tasks only after they are on the new one; undo puts everything back). Management can add a **new client** (name, country, address, notes; email / phone are read from the message itself because the guardrails hide them from the AI; undo makes it inactive). In the Teams app every change summary is a card with **Yes, do it** / **No** (`teams_cards.change_card`, the same as replying yes / no; a stale card is refused). They can also **make** A, B **inactive** or **make** A **active** (also "the above listed projects" from the agent's last answer; **delete** makes them inactive too: the chat never deletes projects for good); done after **yes**. Changes need a clear **yes** ("ok" / a thumbs-up is not enough), and **undo** puts back the PM's latest change of the last 30 days (people back on the projects and tasks, projects back to active / inactive); each undo goes one change further back. PM questions can name and list any project, Completed / inactive too (management: all; a PM: every project they are PM of, with its members and hours); plans and PM commands only use open projects. The AI sees the whole day's chat as context (`services/chat_context.py`, size-limited). Runs as the `chat` service (`docker-compose.chat.yml`, every 10 s) |
| `management-report [--dry-run] [--week-start YYYY-MM-DD] [--email-to EMAIL] [--dm-to EMAIL]` | Mondays: the Weekly Management Intelligence Report for last week to `MANAGEMENT_REPORT_TO` (empty = `PM_EMAIL`), by `MANAGEMENT_REPORT_VIA`: `email` (default, HTML email), `teams` (three Adaptive Cards in the LST Ops app; email for people who have not installed it) or `both`. Exception-based, readable in 5 minutes: portfolio health; 1 executive summary (max 4 sentences); 2 KPI dashboard (this week vs previous, RAG: projects at risk / watch / on hold, hours booked, team utilisation, billable share, billable approved %, idle; 4-week hours chart); 3 management attention (top 5: issue, impact, action, owner, target); 4 projects needing attention only (At Risk / Watch / On Hold from TaskSprint status and project health, or on track with 90%+ of the estimate used; reason, budget used and blockers; the rest only counted); 5 people needing attention only (over 100% or under 60% utilised with hours booked); 6 timesheets, approvals & data gaps; 7 coming up in the next 7 days. No money figures (TaskSprint rates are placeholders, no invoice data). Numbers, statuses and RAG are fixed rules; the summary and attention list are AI from those facts and the blockers / client waits in the week's descriptions (`services/management_report.py`). A sent report's numbers are kept in agent-db `management_report_snapshots` for next week's "previous week"; `--email-to` (email) and `--dm-to` (cards in the app) send a test only and save nothing. A sent report's cards are kept in agent-db `management_report_cards`: management (`CHAT_MANAGER_IDS`) and `MANAGEMENT_REPORT_TO` people can send **management report** in the Agent chat (also "... last week", "... for the week of 30 Nov", "... 2026-10-14"; "refresh" builds it again): a saved report comes at once; otherwise it is built in the background (about a minute, one build per week at a time) and sent when ready: cards in the LST Ops app, a short summary in the signed-in account's chat. Reports of complete past weeks are kept for the next request; the running week is never kept. Teams test mode (`TEAMS_DM_TEST_RECIPIENT`) applies to the Monday cards |
| `weekly-status [--dry-run] [--week-start YYYY-MM-DD] [--check-workbook]` | Weekly Project Status Report draft (the sheet PMs send to management). With `WEEKLY_STATUS_WORKBOOK_URL` it is added as a new tab ("23Nov - 27Nov") to the PM's SharePoint workbook in place (Graph Excel API; existing tabs never changed) and the email to `WEEKLY_STATUS_TO` links to it; otherwise as an Excel attachment. TaskSprint fills PM, type, status, hours booked, approved billable hours, approval state, upcoming task end dates and data checks; AI drafts Weekly Report / Deliverables / Blockers from the week's descriptions (marked "Draft:"). Projects: client projects + `data/weekly_status.json` include / exclude. Fridays |
| `approval-reminders [--dry-run] [--dm-to EMAIL]` | Mondays: each PM gets a Teams message with the hours on their projects submitted but not approved (last 90 days, older than 2 days; their own hours and IGNORE_ID people not counted), per project with who and since when, and a link to TaskSprint approvals; PM_EMAIL gets a summary of every PM's backlog. PMs in `FOLLOWUP_IGNORE_PM_IDS`, or on IGNORE_ID and not in `CHAT_PM_IDS`, get no message (still in the summary) |
| `description-reminders [--dry-run] [--dm-to EMAIL] [--day YYYY-MM-DD] [--include-idle]` | Weekday evenings: each person whose entries for the day have no or a very short description (under 10 characters; leave and Idle left out) gets one Teams message listing them |
| `chat-timesheets [--dry-run] [--user EMAIL]` | Evenings (18:00 IST): each `TIMESHEET_CHAT_USERS` person (also in `CHAT_ALLOCATION_USERS`) gets the 18:00 message in the Agent chat, plan or not: their day's plan (TaskSprint allocations, else the plan they sent in the chat without yes yet, else their Teams group plan matched to their tasks); with no plan they choose their work on the card ("Add work": a searchable Project – Task list of the tasks they are on, hours, description, ticket; up to 3 rows, fewer for very long lists) or type it; not asked when today's timesheet already has entries and there is no plan, or without the LST Ops app when `TEAMS_SEND_VIA=bot` and replies with a description per line as **Project, Task, description** (hours can change, lines can be dropped or added); the agent shows the result and on **yes** saves it in the person's own TaskSprint timesheet through TaskSprint's `POST /agent/timesheet` (all or nothing): submitted for approval (`TIMESHEET_CHAT_MODE=submit`, default) or Draft. The person can also send **timesheet** any time, or fill an earlier day: **timesheet yesterday**, **fill Friday's timesheet**, **timesheet for 16 Dec** (up to `TIMESHEET_CHAT_DAYS_BACK` days back, default 7; keep it equal to TaskSprint's `AGENT_TIMESHEET_DAYS_BACK`; no future days; the card is for that day and saves on it). The card's **Add more work** button keeps what is filled in and shows empty rows for more work, as often as needed. `services/chat_timesheets.py`, agent-db `chat_timesheet_drafts`. Needs TaskSprint with the `agent-timesheet` change and `AGENT_USER_ID=116` there |
| `audit [--days N] [--who TEXT] [--action TEXT]` | Audit log (agent-db `audit_log`): every connector call, PM question in the Agent chat (question, lookups, answer), TaskSprint allocation write, Teams message and email, with who asked, when and the result. `services/audit.py`; never stops the real work; `AUDIT_LOG=off` turns it off |
| `ops-status [--days N] [--check \| --send]` | Observability (`services/observability.py`, agent-db): every OpenAI call is recorded in `ai_usage` (feature, model, tokens, estimated cost from `PRICES`, ms, errors, who it was for) and every command run in `job_runs`. Without flags: jobs (runs, failures, last error), missed scheduled jobs and AI cost per feature / day / person for the last N days (default 7), and possibly misunderstood Agent chat messages (`services/misreads.py`: the agent could not help, the person asked again within 5 minutes, or it failed; text kept in agent-db `chat_allocation_messages.text`) to add to the chat test set. `--check` (hourly cron) alerts about scheduled jobs that did not run (`SCHEDULE`, UTC; only commands seen before); `--send` emails the weekly summary. Alerts go to `OPS_ALERT_TO` (Teams: the app if installed, else the signed-in account; email otherwise), once per problem per 6 h (`ops_alerts`): a failed command, the chat service failing 6 rounds in a row, the bot failing 3 times in a row, the chat failing for one person 3 rounds in a row (one Graph hiccup is not alerted), a missed job. Never stops the real work; `OBSERVABILITY=off` turns it off (tests) |
| `rag-index [--full] [--days N]` | RAG (`services/rag.py`): timesheet descriptions (15+ characters, not Idle / Leave, all history and all users) embedded with OpenAI (`RAG_EMBED_MODEL`, default text-embedding-3-small, `RAG_DIMENSIONS` 512) into agent-db `rag_chunks` (pgvector; agent-db is built from `docker/agent-db`, postgres:16-alpine + pgvector). Nightly: the last `RAG_WINDOW_DAYS` (60) are compared with TaskSprint (new / changed embedded, deleted removed); `--full` does all history (first run). The PM assistant's **search_work** lookup finds work by meaning ("who worked on SSO", "when did we upgrade NetSuite for Protecta", ticket ids also as text), limited in SQL to the asker's projects (management all) and without IGNORE_ID people. `RAG=off` turns search off |
| `tasksprint-check [--user ID]` | Log in to the TaskSprint API as the agent account (user 116) and list today's allocations; read only |
| `daily [--dry-run] [--dm-to EMAIL]` | 10:00 missing/incomplete timesheet reminders; `TIMESHEET_REMINDER_CHANNEL` email, teams or both |
| `weekly`, `weekly-report`, `weekly-billable-report`, `monday-summary` | Older weekly reminders and Excel reports (SharePoint upload) |

## Running locally (this PC)
- Always use `.venv\Scripts\python.exe scripts\local_run.py <command> [args] [--email-to ME] [--today YYYY-MM-DD]`.
  It sends email to Mailpit by default, or only to `--email-to`. It uses the local agent-db and refuses SharePoint uploads.
- Needs: the SSH tunnel to the PM DB on 127.0.0.1:3307:
  `ssh -i ~/.ssh/tasksprint_vps -N -L 3307:localhost:3307 root@145.223.21.61`.
  For agent-db / Mailpit: `docker compose -f docker-compose.yml -f docker-compose.local.yml up -d agent-db mailpit`.
- Tests: `.venv\Scripts\python.exe -m unittest discover tests`. They must pass before any commit.

## Running on the VPS
- If the working folder is `/opt/agent` on `srv707772`, you are on the VPS. Run commands as
  `docker compose run --rm agent <command> [args]`, not `local_run.py`. No tunnel is needed.
- Helper scripts on the VPS:
  - TaskSprint questions (needs the image's Python packages):
    `docker compose run --rm --entrypoint python agent scripts/pm_query.py ...`
  - `.env` lists: `python3 scripts/env_list.py ...` (stdlib only, runs on the host).
- **Code and `data/*.json` are copied into the image.** After `git pull` or any edit under `data/`, run
  `docker compose build`, or the runs keep using the old files. `.env` changes need no rebuild.
- In test mode, all email goes to `EMAIL_TEST_RECIPIENT` from `.env`. For a one-off test, pass
  `-e EMAIL_TEST_RECIPIENT=<user>` to `docker compose run`.
- **The server is shared with many production apps.** Only touch the `agent` compose project (`agent-agent-run-*`,
  `agent-agent-db`). Never stop, restart, exec into or remove other containers, and never change other crontab lines.
  Ask before any `sudo` command.
- The server clock is UTC. The cron schedule is in the ops-deploy skill.

## LST Ops connector (claude.ai)
- `mcp_server/` is a remote MCP server: PMs and management add it in claude.ai and ask in plain words.
  Tools: `teams_allocations`, `project_health`, `daily_operations`, `resource_forecast`, `logged_hours`,
  `email_me_report` (to the asker only), `remind_to_post_plan`, `audit_log`, `whoami`. All read TaskSprint read-only.
- Scope (`mcp_server/scope.py`, same rules as the Agent chat): management (`CHAT_MANAGER_IDS` or `MCP_MANAGERS`
  emails) sees everything; a PM sees their active projects and those projects' members (a member's time elsewhere
  shows as "Other projects"); anyone else only their own data; an email not linked to a TaskSprint person sees
  nothing. `email_me_report` and `audit_log` are management only; a PM's `remind_to_post_plan` only reaches members.
- `remind_to_post_plan` sends a Teams message from the agent account (teams-signin) asking named people to post today's
  plan (the 11:00 reminder text; it does not say who asked). Only `MCP_SENDERS` may use it (same format, empty = nobody). It follows `TEAMS_DM_TEST_RECIPIENT`,
  and sends at most one per person per day.
- Sign-in is Microsoft Entra (separate app registration, `MCP_AZURE_*`). Who may use it: `MCP_ALLOWED_USERS`
  (emails, `@domain` or `*`), `MCP_SENDERS` and `MCP_MANAGERS`, editable with `env_list.py`; then restart the `mcp` service.
- On the VPS: `docker compose -f docker-compose.yml -f docker-compose.mcp.yml up -d --build mcp`
  (also after `git pull`). Logs show who asked for what: `... logs --tail 100 mcp`.

## Rules (always)
- **The TaskSprint DB is read-only.** Never write to it. For questions use `scripts/pm_query.py`; it only allows SELECT.
  The only TaskSprint writes go through the TaskSprint API as the agent account (`TASKSPRINT_URL`,
  `TASKSPRINT_AGENT_EMAIL`, `TASKSPRINT_AGENT_PASSWORD`), from the Agent chat (`chat-allocations` / bot), and each one is
  in the audit log: allocations after the person replies yes (no TaskSprint email: the agent sends `notify: false`; only a PM allocating someone else emails them); putting someone on a
  project or task, or creating the missing task, after the PM replies **add** to the agent's request; creating a new
  project and its tasks after a PM describes it (**new project** ...) and replies yes (`services/pm_changes.py`);
  inviting a new TaskSprint user after a PM in `CHAT_CHANGE_PM_IDS` or management fills in **new user** and
  presses Create user / replies yes (`services/user_changes.py`; TaskSprint emails the person the invite);
  taking people off a project or task after a PM in `CHAT_CHANGE_PM_IDS` sends **remove** ... and replies yes;
  making projects inactive / active after such a PM asks and replies yes (never deleting projects), and **undo** of those
  changes;
  a person's timesheet for the day after they reply yes (`chat-timesheets`, TaskSprint `POST /agent/timesheet`, which
  only the agent account may call; the entries belong to the person).
  TaskSprint's role for the agent account (user 116) decides what works: its "Project Manager" role (restricted) can
  create projects and tasks but can only edit projects it is the PM of, so **add** on other PMs' projects needs a role
  without that restriction.
- **Test mode first.** Never send email or Teams messages to anyone except the user without asking first.
  Use `--email-to <user>` for email and `--dm-to <someone else>` for Teams. Teams cannot message the signed-in account itself.
- **Never print, commit or copy secrets.** Don't read `.env` whole. Never run `docker compose config` or
  `docker inspect` on the agent: they print every `.env` value. To check compose, use `docker compose config --services`. Use `scripts/env_list.py` for the allowed non-secret
  keys; the user edits secrets (passwords, keys, tokens) themselves.
- **Never commit** `.env`, generated `*.html` / `*.pdf` reports, or `data/teams_samples.json`.
  `AI_OPERATIONS_AGENT_BLUEPRINT.md` is gitignored.
- **Commits:** the user commits from Windows cmd. Show the message first and save it to a file for `git commit -F <file>`.
  **No Co-Authored-By or any Claude attribution: LST-Hub is the only author.**
- **Hours are seconds** in the DB (Timesheet.duration, ResourceAllocation.duration). Always filter `workspaceId = 3`.
- **Matching people by email:** the PM-tool `User.email`, `data/office_emails.json` and `data/active_emp.json` (user id -> email).

## Where settings live
- `.env`:
  - `IGNORE_ID`: excluded from every report.
  - `TEAMS_PLAN_IGNORE_IDS`: not expected to post plans.
  - `CHAT_ALLOCATION_USERS`: emails whose 1:1 chat with the agent is read for plans (empty = nobody). Listed people
    use the chat even when on IGNORE_ID (IGNORE_ID only keeps them out of reports, reminders and timesheet checks).
  - `CHAT_PM_IDS`: PMs on IGNORE_ID who still get PM messages: "please add X to your project" (chat-allocations)
    and approval-reminders.
  - `CHAT_MANAGER_IDS`: management in the Agent chat: PM commands over all projects (PMs see only their own).
  - `CHAT_CHANGE_PM_IDS`: PMs (user IDs) for whom the agent changes TaskSprint from the chat: their **add** reply
    puts the person on the project / task, and they may use **new project** and **new user** (management in
    `CHAT_MANAGER_IDS` may use **new user** too, with any role). Empty = nobody.
  - `TIMESHEET_CHAT_USERS`: emails who fill their timesheet through the Agent chat (`chat-timesheets`; empty = nobody;
    they must also be in `CHAT_ALLOCATION_USERS`). `TIMESHEET_CHAT_MODE`: submit (default) or draft.
  - `CHAT_PM_TEST_RECIPIENT`: test mode for those PM messages only (wins over `TEAMS_DM_TEST_RECIPIENT`).
  - `FOLLOWUP_IGNORE_PM_IDS`.
  - `WEEKLY_STATUS_TO`: who gets the weekly status draft (empty = `PM_EMAIL`).
  - `MANAGEMENT_REPORT_TO`: who gets the weekly management report (empty = `PM_EMAIL`). `MANAGEMENT_REPORT_VIA`:
    email (default), teams (LST Ops app; email for people without it) or both.
  - `WEEKLY_STATUS_WORKBOOK_URL`: SharePoint link to the status workbook; each week becomes a new tab (uses the
    `TENANT_ID` / `CLIENT_ID` / `CLIENT_SECRET` app, which needs write access to that file).
  - `PM_EMAIL`: summary report recipients.
  - `SUMMARY_VIA` (teams by default | email | both): the 11:00 plan-check summary (to `PM_EMAIL`) and the weekly ops
    summary (`ops-status --send`, to `OPS_ALERT_TO`) go to Teams (`services/summaries.py`: a card in the LST Ops app,
    or the signed-in account as `TEAMS_SEND_VIA` allows). In Teams test mode the Teams copy goes to the test recipient.
  - `EMAIL_FALLBACK` (off by default | on): with on, a Teams reminder, summary, alert or management report that Teams
    could not deliver is emailed instead; off = Teams only (logged as not sent). `TIMESHEET_REMINDER_CHANNEL=email|both`
    and `SUMMARY_VIA=email|both` still email on purpose.
  - `OPS_ALERT_TO`: who gets failure / missed-job alerts and the weekly ops summary (`ops-status`; empty = none).
  - Test recipients and email transport settings (`EMAIL_TRANSPORT` smtp|graph, `GRAPH_SENDER_MAILBOX`).
  - Teams app: `BOT_APP_ID`, `BOT_APP_PASSWORD` (secret), `BOT_TENANT_ID` (default `TENANT_ID`), `BOT_HOST`,
    `TEAMS_SEND_VIA` (user | auto | bot), `BOT_SUGGESTIONS` (on | off), `BOT_APP_TYPE` (SingleTenant, the default, for an Azure Bot and for bots made in the Teams Developer Portal now; MultiTenant only for an old multi-tenant registration. Wrong type: messages arrive but every call back to Teams gets 401).
  - `OPENAI_ASSISTANT_MODEL`: model for PM / management questions and the management report narrative (default gpt-5.5;
    the rest uses `OPENAI_EXTRACTION_MODEL`, default gpt-5.4-mini). GPT-5 settings are adapted in one place
    (`ai_router.adapt`): no `max_tokens` (max_completion_tokens), `OPENAI_REASONING_EFFORT` (default none, as fast as
    gpt-4.1), temperature only without reasoning, and with function tools always none (chat completions refuses
    more). Prices for the cost estimate are in `services/observability.py` `PRICES`.
  - Guardrails (`services/guardrails.py`, applied to every OpenAI call in `observability.tracked` and to RAG
    embeddings): personal data and secrets are removed before text goes to OpenAI (emails outside
    `GUARDRAIL_EMAIL_DOMAINS`, default lstconsultancy.com; phones; card / Aadhaar / PAN numbers; keys, passwords);
    instruction-like text in descriptions, chat and lookup results ("ignore previous instructions", "you are now")
    is replaced and every system prompt ends with a SAFETY rule; `OPENAI_DAILY_BUDGET_USD` (0 = no limit) stops AI
    calls for the rest of the UTC day once reached (fixed fallbacks keep working; OPS_ALERT_TO is told);
    `CHAT_RATE_LIMIT_PER_HOUR` (default 60) per person in the Agent chat; a PM answer with numbers but no lookup is
    asked again with a lookup required. The person's own timesheet, plan and new-project text is never rewritten.
    Findings: `audit --action guardrail`. `GUARDRAILS=off` turns them off (tests).
  - `PM_AGENT` (tools by default | rules): with tools, every message from a PM / management (except exact replies:
    yes / no / undo / cancel / add / done, card buttons, open drafts) goes to ONE AI (`services/pm_assistant.py`) with
    the read-only lookups plus action tools (add_people, remove_people, change_projects, new_project, new_user,
    remind_people, approve_request, pm_done, my_plan, my_tasks_list, add_me, fill_my_timesheet, management_report,
    undo_last_change). An action only becomes the exact command text the fixed handlers read (`pm_changes.command_lines`),
    so the checks, the yes step and undo are the code's; OpenAI down = the keyword rules. `rules`: the older keyword
    rules + intent classifier. Test set: `python scripts/eval_chat.py [--mode new|old|both]` grades the first decision
    for each case in `data/evals/chat_cases.json` (real chat messages: gitignored; ~$1 a run). Add every misread
    message there before fixing it; a change ships only when the set stays at 100%.
  - Cache + router (`services/ai_router.py`, `services/lookup_cache.py`): `AI_ROUTER` (off by default | on) sends short plain PM
    questions to `OPENAI_SIMPLE_MODEL` (default the extraction model) and summaries, comparisons, reasons and advice to
    the assistant model; an empty or "could not find" answer from the small model is asked again on the main one.
    Every OpenAI call that hits a rate limit, timeout or server error is tried once on `OPENAI_FALLBACK_MODEL`
    (default the other family: gpt-5.5 -> gpt-4.1, gpt-5.4-mini -> gpt-4.1-mini). The PM assistant's TaskSprint SELECTs are cached for `LOOKUP_CACHE_SECONDS`
    (default 120, 0 = off; raw rows, scoping applies after; cleared by every TaskSprint write the agent makes). Its
    system prompt keeps the fixed instructions first and the asker / date part last, for OpenAI's prompt cache.
  - `WATCHDOG` (on | off), `WATCHDOG_SECONDS` (900): the chat and bot services exit when one round / message runs longer than that, and docker starts them again (`services/watchdog.py`). agent-db connections have connect / TCP keepalive timeouts (`agent_store.engine_options`), so a replaced agent-db fails a round instead of hanging it; a failed round drops the pool.
- `data/teams_aliases.json`: Teams chat spelling -> exact TaskSprint person or project name.
- `data/holidays.json`: company holidays, plus floaters `{"type": "floater", "employee_ids": [..]}`.
- `data/employee_skills.json`: skills and roles for the forecast.
- `data/weekly_status.json`: internal projects to include in (or projects to exclude from) the weekly status report.
- The VPS has its own `.env` and its own data files (from git). A local change needs a commit + `git pull` on the VPS,
  or the same `.env` edit there.

## Skills
Use the skills in `.claude/skills/`:
- `ops-run`: run reports.
- `ops-config`: change ignore lists, aliases, holidays.
- `ops-lookup`: answer questions from the data.
- `ops-teams`: Teams sign-in and reminders.
- `ops-deploy`: VPS.
