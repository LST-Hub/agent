"""
TaskSprint web API, used as the agent's own TaskSprint account (TASKSPRINT_AGENT_EMAIL).

TaskSprint has no API keys: it uses NextAuth sessions. The client logs in like the login
page does (GET /api/auth/csrf, then POST /api/auth/callback/credentials) and keeps the
session cookie for the rest of the run. Every write is done as the agent account, so
TaskSprint records it as createdBy = the agent.

Responses look like {"success": bool, "data": ..., "message": str}. A missing or expired
session comes back as HTTP 500 ("Some Internal Error Occured"), not 401.

Settings (.env): TASKSPRINT_URL (e.g. https://app.tasksprint.app), TASKSPRINT_AGENT_EMAIL,
TASKSPRINT_AGENT_PASSWORD. The password is only sent to TaskSprint's own login endpoint.
"""

import logging
from datetime import date
from typing import Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

SESSION_COOKIES = ("__Secure-next-auth.session-token", "next-auth.session-token")
DONT_REPEAT = "DontRepeat"


class TaskSprintError(Exception):
    """Login failed or TaskSprint refused a request."""


class TaskSprintClient:
    def __init__(self, base_url: str, email: str, password: str, http: Optional[requests.Session] = None,
                 timeout: int = 30):
        if not base_url or not email or not password:
            raise TaskSprintError("TASKSPRINT_URL, TASKSPRINT_AGENT_EMAIL and TASKSPRINT_AGENT_PASSWORD must be set in .env")
        self.base_url = base_url.rstrip("/")
        self.email = email
        self._password = password
        self.http = http or requests.Session()
        self.timeout = timeout
        self.logged_in = False

    # ------------------------------------------------------------ login

    def login(self) -> None:
        r = self.http.get(f"{self.base_url}/api/auth/csrf", timeout=self.timeout)
        try:
            csrf = r.json().get("csrfToken") if r.status_code == 200 else None
        except ValueError:
            csrf = None
        if not csrf:
            raise TaskSprintError(f"TaskSprint login page did not answer ({r.status_code}). Check TASKSPRINT_URL.")
        r = self.http.post(f"{self.base_url}/api/auth/callback/credentials", timeout=self.timeout,
                           allow_redirects=False,
                           data={"csrfToken": csrf, "email": self.email, "password": self._password, "json": "true"})
        if not any(name in self.http.cookies for name in SESSION_COOKIES):
            reason = ""
            try:
                reason = (r.json() or {}).get("url", "")
            except ValueError:
                pass
            raise TaskSprintError(f"TaskSprint login failed for {self.email} ({r.status_code} {reason[-120:]}). "
                                  "Check TASKSPRINT_AGENT_EMAIL / TASKSPRINT_AGENT_PASSWORD; the account needs a "
                                  "password login, not Google sign-in.")
        self.logged_in = True
        logger.info(f"Logged in to TaskSprint as {self.email}.")

    def _ensure_login(self):
        if not self.logged_in:
            self.login()

    def session_info(self) -> Dict:
        """The NextAuth session of the agent account (user name, email, role ...)."""
        self._ensure_login()
        r = self.http.get(f"{self.base_url}/api/auth/session", timeout=self.timeout)
        r.raise_for_status()
        return r.json() or {}

    # ------------------------------------------------------------ API calls

    def _call(self, method: str, path: str, **kw):
        self._ensure_login()
        r = self.http.request(method, f"{self.base_url}/api/v1{path}", timeout=self.timeout, **kw)
        try:
            body = r.json()
        except ValueError:
            raise TaskSprintError(f"{method} {path}: TaskSprint answered {r.status_code} without JSON")
        if method.upper() != "GET":                 # the agent changed TaskSprint: cached reads are out of date
            from services import lookup_cache
            lookup_cache.clear()
        if r.status_code != 200 or not body.get("success"):
            raise TaskSprintError(f"{method} {path}: {r.status_code} {body.get('message') or ''}".strip())
        return body.get("data")

    def allocations(self, start: date, end: date, user_id: Optional[int] = None) -> List[Dict]:
        """Resource allocations the agent account can see (an admin-like role sees everyone's)."""
        params = {"startDate": start.isoformat(), "endDate": end.isoformat()}
        if user_id is not None:
            params["allocatedUserId"] = user_id
        return self._call("GET", "/resource-allocation", params=params) or []

    def create_allocation(self, project_id: int, day: date, tasks: List[Dict], notify: bool = True) -> None:
        """
        One-day allocation ("Don't Repeat") on one project. tasks: [{"employeeId", "taskId", "seconds"}].
        TaskSprint emails each employee about the allocation, unless notify is False: then "notify": false is
        sent, which TaskSprint honours for the agent account only (a person's own confirmed plan: no email).
        Never retried automatically: a failure after TaskSprint saved the rows would otherwise create them twice.
        """
        if not tasks:
            return
        body = {
            "projectId": int(project_id),
            "date": day.isoformat(),
            "repetationType": DONT_REPEAT,
            "tasksData": [{"employeeId": int(t["employeeId"]), "taskId": int(t["taskId"]),
                           "duration": int(t["seconds"])} for t in tasks],
        }
        if not notify:
            body["notify"] = False
        from services import audit
        employees = sorted({t["employeeId"] for t in body["tasksData"]})
        try:
            self._call("POST", "/resource-allocation", json=body)
        except Exception as exc:
            audit.record("tasksprint_allocation", target=f"project {project_id}, employee(s) {employees}",
                         params=body, result=str(exc), ok=False)
            raise
        audit.record("tasksprint_allocation", target=f"project {project_id}, employee(s) {employees}",
                     params=body, result="saved")

    def delete_allocation(self, allocation_id: int) -> None:
        """Delete one allocation row (TaskSprint's DELETE /resource-allocation/<id>; undo of the agent's own rows).
        Timesheets / today's tasks linked to it stay, unlinked."""
        self._write("DELETE", f"/resource-allocation/{int(allocation_id)}", f"allocation {allocation_id}", {},
                    "delete allocation")

    def review_timesheets(self, ids: List[int], approve: bool, note: str = "", email_rows: List[Dict] = ()) -> None:
        """Approve or reject Pending timesheet entries (TaskSprint's PATCH /approvals/timesheet, the Approvals page).
        TaskSprint records the agent account as approver. Its reject email goes to the owners of email_rows
        ({submitedById, projectName, taskName, duration, date, ticket, description}); on approve none is sent
        (that call mails whatever rows it is given, so none are given)."""
        body = {"id": [int(i) for i in ids], "approved": bool(approve), "rejected": not approve,
                "rejectionNote": None if approve else (note or ""),
                "multipleTimesheetsData": [] if approve else list(email_rows)}
        self._write("PATCH", "/approvals/timesheet", f"{len(ids)} timesheet entr{'y' if len(ids) == 1 else 'ies'}",
                    body, "approve timesheets" if approve else "reject timesheets")

    def get_user(self, user_id: int) -> Dict:
        return self._first(self._call("GET", f"/users/{int(user_id)}"))

    USER_KEYS = ("firstName", "lastName", "designation", "phoneNumber", "hiringDate", "zipCode", "country", "address",
                 "notes", "active", "canBePM", "canBeSupervisor", "billable", "billableCost", "billableRate",
                 "supervisorId", "departmentId", "workCalendarId", "timeZone", "roleId", "type", "gender")

    @classmethod
    def user_body(cls, u: Dict) -> Dict:
        """TaskSprint's PUT /users/<id> body with everything the user has now (the PUT sets every field; the email
        never changes there). Its checks need billableCost / billableRate numbers and a string image or none."""
        body = {k: u.get(k) for k in cls.USER_KEYS}
        body["billableCost"] = body.get("billableCost") or 0
        body["billableRate"] = body.get("billableRate") or 0
        body["name"] = u.get("name")
        if isinstance(u.get("image"), str) and u.get("image"):
            body["image"] = u["image"]
        return body

    def update_user(self, user_id: int, changes: Dict) -> Dict:
        """Change some of a user's fields (PUT body keys, e.g. supervisorId, departmentId, roleId, designation,
        active); the rest stays. Returns the old values of those keys."""
        u = self.get_user(user_id)
        body = self.user_body(u)
        old = {k: body.get(k) for k in changes}
        body.update(changes)
        if "firstName" in changes or "lastName" in changes:
            body["name"] = f"{body.get('firstName') or ''} {body.get('lastName') or ''}".strip()
        self._write("PUT", f"/users/{int(user_id)}", f"user {user_id}", body,
                    "edit user: " + ", ".join(sorted(changes)))
        return old

    def create_client(self, name: str, email: str = "", phone: str = "", country: str = "", address: str = "",
                      notes: str = "") -> Dict:
        """A new client (TaskSprint's POST /client; the name must be free)."""
        body = {"clientName": name, "clientEmail": email or None, "phoneNumber": phone or None,
                "country": country or None, "address": address or None, "notes": notes or None}
        return self._first(self._write("POST", "/client", f"client '{name}'", body, "create client"))

    def set_client_active(self, client_id: int, active: bool) -> None:
        """TaskSprint's PATCH /client/<id>: the client list's on/off switch (undo of a new client)."""
        self._write("PATCH", f"/client/{int(client_id)}", f"client {client_id}", {"active": bool(active)},
                    "make client active" if active else "make client inactive")

    # ------------------------------------------------------------ project / task changes (PM approved)
    #
    # TaskSprint's PUT for a task or project replaces the whole record, so the current values are read first
    # and sent back unchanged, with only the people added. Its role decides what the agent account may do: a
    # "Project Manager" role (restricted to its own projects) can create projects and tasks, but can read and
    # edit only projects it is the PM of; a role without that restriction can edit any project.

    def _write(self, method: str, path: str, target: str, body: Dict, what: str):
        from services import audit
        try:
            data = self._call(method, path, json=body)
        except Exception as exc:
            audit.record("tasksprint_change", target=target, params={"what": what, **body}, result=str(exc), ok=False)
            raise
        audit.record("tasksprint_change", target=target, params={"what": what, **body}, result="saved")
        return data

    @staticmethod
    def _first(data):
        return (data[0] if isinstance(data, list) and data else data) or {}

    def get_task(self, task_id: int) -> Dict:
        return self._first(self._call("GET", f"/task/{int(task_id)}"))

    def get_project(self, project_id: int) -> Dict:
        return self._first(self._call("GET", f"/project/{int(project_id)}"))

    def add_task_users(self, task_id: int, user_ids: List[int]) -> bool:
        """Put people on an existing task. False when they are all on it already."""
        return self._task_users(task_id, add=user_ids)

    def remove_task_users(self, task_id: int, user_ids: List[int]) -> bool:
        """Take people off a task. False when none of them is on it."""
        return self._task_users(task_id, remove=user_ids)

    def _task_users(self, task_id: int, add: List[int] = (), remove: List[int] = ()) -> bool:
        t = self.get_task(task_id)
        current = [(tu.get("user") or {}) for tu in t.get("taskUsers") or []]
        have = {int(u["id"]) for u in current if u.get("id") is not None}
        new = [int(u) for u in add if int(u) not in have]
        gone = {int(u) for u in remove if int(u) in have}
        if not new and not gone:
            return False
        users = [{"id": int(u["id"]), "value": int(u["id"]), "label": u.get("name") or ""} for u in current
                 if u.get("id") is not None and int(u["id"]) not in gone] + [{"id": u, "value": u, "label": ""}
                                                                            for u in new]
        body = self.task_body(t)
        body["assignedUsers"] = users
        what = (f"add user(s) {new} to task" if new else "") + (" and " if new and gone else "") + \
            (f"remove user(s) {sorted(gone)} from task" if gone else "")
        self._write("PUT", f"/task/{int(task_id)}", f"task {task_id}", body, what)
        return True

    @staticmethod
    def task_body(t: Dict) -> Dict:
        """TaskSprint's PUT /task/<id> body with everything the task has now (the PUT replaces all fields)."""
        ref = lambda key: t.get(key + "Id") if t.get(key + "Id") is not None else (t.get(key) or {}).get("id") \
            if isinstance(t.get(key), dict) else None
        users = [(tu.get("user") or {}) for tu in t.get("taskUsers") or []]
        return {"taskName": t.get("name"), "description": t.get("description"),
                "priorityId": ref("priority"), "taskTypeId": ref("taskType"), "statusId": ref("status"),
                "startDate": t.get("startDate"), "estimatedEndDate": t.get("estimatedEndDate"),
                "actualEndDate": t.get("actualEndDate"), "estimatedTime": t.get("estimatedTime") or 0,
                "assignedUsers": [{"id": int(u["id"]), "value": int(u["id"]), "label": u.get("name") or ""}
                                  for u in users if u.get("id") is not None],
                "billable": t.get("billable"), "active": t.get("active")}

    def update_task(self, task_id: int, changes: Dict) -> Dict:
        """Change some of a task's fields (PUT body keys: taskName, statusId, priorityId, taskTypeId, startDate,
        estimatedEndDate, actualEndDate, estimatedTime, billable, active, description); the rest and its people
        stay. Returns the old values of those keys."""
        t = self.get_task(task_id)
        body = self.task_body(t)
        old = {k: body.get(k) for k in changes}
        body.update(changes)
        self._write("PUT", f"/task/{int(task_id)}", f"task {task_id}", body, "edit task: " + ", ".join(sorted(changes)))
        return old

    def add_project_users(self, project_id: int, user_ids: List[int]) -> bool:
        """Make people members of an existing project. False when they are all members already."""
        return self._project_users(project_id, add=user_ids)

    def remove_project_users(self, project_id: int, user_ids: List[int]) -> bool:
        """Take people out of a project (members). False when none of them is a member."""
        return self._project_users(project_id, remove=user_ids)

    def _project_users(self, project_id: int, add: List[int] = (), remove: List[int] = ()) -> bool:
        p = self.get_project(project_id)
        current = [(pu.get("user") or {}) for pu in p.get("projectUsers") or []]
        have = {int(u["id"]) for u in current if u.get("id") is not None}
        new = [int(u) for u in add if int(u) not in have]
        gone = {int(u) for u in remove if int(u) in have}
        if not new and not gone:
            return False
        keep = sorted(have - gone)
        body = self.project_body(p)
        body["assignUsers"] = [{"id": u} for u in keep] + [{"id": u} for u in new]
        what = (f"add user(s) {new} to project" if new else "") + (" and " if new and gone else "") + \
            (f"remove user(s) {sorted(gone)} from project" if gone else "")
        self._write("PUT", f"/project/{int(project_id)}", f"project {project_id}", body, what)
        return True

    @staticmethod
    def project_body(p: Dict) -> Dict:
        """TaskSprint's PUT /project/<id> body with everything the project has now (the PUT replaces all fields;
        the client cannot be changed there)."""
        ref = lambda key: (p.get(key) or {}).get("id") if isinstance(p.get(key), dict) else p.get(key + "Id")
        members = [(pu.get("user") or {}).get("id") for pu in p.get("projectUsers") or []]
        return {"projectName": p.get("name"), "assignUsers": [{"id": int(u)} for u in members if u is not None],
                "estimatedTime": p.get("estimatedTime") or 0, "description": p.get("description"),
                "statusId": ref("status"), "priorityId": ref("priority"), "pmId": ref("pm"),
                "startDate": p.get("startDate"), "estimatedEndDate": p.get("estimatedEndDate"),
                "actualEndDate": p.get("actualEndDate"), "active": p.get("active"),
                "canSupervisorApproveTime": p.get("canSupervisorApproveTime"), "ticket": p.get("ticket"),
                "billable": p.get("billable"), "projectTypeId": ref("projectType")}

    def update_project(self, project_id: int, changes: Dict) -> Dict:
        """Change some of a project's fields (PUT body keys: projectName, statusId, priorityId, pmId, projectTypeId,
        startDate, estimatedEndDate, actualEndDate, estimatedTime, billable, ticket, description,
        canSupervisorApproveTime); everything else stays as it is now. Returns the old values of those keys."""
        p = self.get_project(project_id)
        body = self.project_body(p)
        old = {k: body.get(k) for k in changes}
        body.update(changes)
        self._write("PUT", f"/project/{int(project_id)}", f"project {project_id}", body,
                    "edit project: " + ", ".join(sorted(changes)))
        return old

    def set_project_active(self, project_id: int, active: bool) -> None:
        """Make a project inactive (or active again): TaskSprint's PATCH /project/<id>, the list's on/off switch.
        Nothing else of the project changes; its tasks, hours and people stay."""
        self._write("PATCH", f"/project/{int(project_id)}", f"project {project_id}", {"active": bool(active)},
                    "make project active" if active else "make project inactive")

    def save_timesheet(self, user_id: int, day: date, entries: List[Dict], submit: bool = True) -> Dict:
        """
        Timesheet entries for a person (TaskSprint POST /agent/timesheet: only the agent account may call it;
        the entries belong to the person). entries: [{projectId, taskId, duration (seconds), description,
        ticket?, resourceAllocationId?}]. submit=True sends them for approval like the Submit button.
        All or nothing: TaskSprint saves none when one is refused. Never retried automatically.
        """
        from services import audit
        body = {"userId": int(user_id), "date": day.isoformat(), "submit": bool(submit), "entries": entries}
        target = f"timesheet of user {user_id} on {day.isoformat()}"
        try:
            data = self._call("POST", "/agent/timesheet", json=body)
        except Exception as exc:
            audit.record("tasksprint_timesheet", target=target, params=body, result=str(exc), ok=False)
            raise
        result = self._first(data)
        audit.record("tasksprint_timesheet", target=target, params=body,
                     result=f"{result.get('status') or 'saved'}: ids {result.get('ids')}")
        return result

    def invite_user(self, body: Dict) -> Dict:
        """Create a TaskSprint user the way its Users page invites one (POST /users/invite): TaskSprint emails the
        person a sign-up link and puts them on the Idle and Leave projects. Needs the Users create right."""
        return self._first(self._write("POST", "/users/invite", f"new user {body.get('email')}", body,
                                       "invite user"))

    def create_task(self, project_id: int, name: str, status_id: int, user_ids: List[int], billable=None) -> Dict:
        body = {"taskName": name, "projectId": int(project_id), "statusId": int(status_id),
                "assignUsers": [{"id": int(u)} for u in user_ids], "estimatedTime": 0}
        if billable is not None:
            body["billable"] = bool(billable)
        return self._first(self._write("POST", "/task", f"project {project_id}", body, f"create task '{name}'"))

    def create_project(self, name: str, client_id: int, pm_id: int, status_id: int, user_ids: List[int],
                       billable: bool, project_type_id: Optional[int] = None, start: Optional[date] = None,
                       end: Optional[date] = None, estimate_seconds: int = 0, description: str = "") -> Dict:
        body = {"projectName": name, "clientId": int(client_id), "pmId": int(pm_id), "statusId": int(status_id),
                "assignUsers": [{"id": int(u)} for u in user_ids], "billable": bool(billable),
                "estimatedTime": int(estimate_seconds or 0), "description": description or None,
                "projectTypeId": project_type_id, "startDate": start.isoformat() if start else None,
                "estimatedEndDate": end.isoformat() if end else None, "ticket": False}
        return self._first(self._write("POST", "/project", f"new project '{name}'", body, "create project"))
