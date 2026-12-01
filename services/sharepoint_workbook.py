"""
Add one tab to an Excel workbook on SharePoint, in place, through the Microsoft Graph Excel API.

Used by weekly-status to put each week's draft into the workbook the PM keeps (one tab per week). The file is never
downloaded and uploaded again, so other tabs, formatting and the PM's edits are never rewritten, and it works while
someone has the workbook open. An existing tab with the same name is left alone (never overwritten).

App: the Microsoft Entra app in TENANT_ID / CLIENT_ID / CLIENT_SECRET (client credentials), with permission to write
that file (Sites.ReadWrite.All, or Sites.Selected with write on the site).
Workbook: WEEKLY_STATUS_WORKBOOK_URL, a SharePoint link to the file ("Copy link" in SharePoint / Teams).
"""

import base64
import logging
import re
from typing import Callable, List, Optional, Sequence
from urllib.parse import quote

import requests

from services.allocation_matching import normalize

logger = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
BAD_TAB_CHARS = re.compile(r"[\[\]:*?/\\]")


class WorkbookError(RuntimeError):
    pass


def graph_token(tenant_id: str, client_id: str, client_secret: str, http=requests) -> str:
    if not (tenant_id and client_id and client_secret):
        raise WorkbookError("TENANT_ID, CLIENT_ID and CLIENT_SECRET must be set to write the SharePoint workbook")
    r = http.post(f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
                  data={"client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials",
                        "scope": "https://graph.microsoft.com/.default"}, timeout=30)
    if r.status_code != 200:
        raise WorkbookError(f"Microsoft sign-in for the workbook failed ({r.status_code})")
    return r.json()["access_token"]


def share_id(url: str) -> str:
    """Graph id for a sharing / file link: u! + base64url without padding."""
    return "u!" + base64.urlsafe_b64encode(url.strip().encode()).decode().rstrip("=")


def tab_name(text: str) -> str:
    """A valid Excel tab name (max 31 characters, none of []:*?/\\)."""
    return BAD_TAB_CHARS.sub("-", text).strip()[:31]


def col_letter(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def align_to_headers(our_columns: Sequence[str], their_headers: Sequence[str]) -> List[str]:
    """The PM's column order (matched by name, ignoring case / spaces / punctuation), then our extra columns."""
    if not their_headers:
        return list(our_columns)
    ours = {normalize(c): c for c in our_columns}
    out = []
    for h in their_headers:
        if not str(h or "").strip():
            continue
        out.append(ours.get(normalize(str(h)), str(h)))
    used = {normalize(c) for c in out}
    return out + [c for c in our_columns if normalize(c) not in used]


class WorkbookClient:
    def __init__(self, url: str, token: Callable[[], str], http=requests):
        if not url:
            raise WorkbookError("WEEKLY_STATUS_WORKBOOK_URL is not set")
        self.url, self._token_fn, self.http = url, token, http
        self._token: Optional[str] = None
        self.base: Optional[str] = None
        self.web_url = ""
        self.name = ""
        self.latest_tab: Optional[str] = None

    def _call(self, method: str, path: str, **kw):
        if self._token is None:
            self._token = self._token_fn()
        r = self.http.request(method, path if path.startswith("http") else GRAPH + path,
                              headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
                              timeout=60, **kw)
        if r.status_code >= 400:
            hint = {401: "sign-in rejected", 403: "the app has no write access to this file",
                    404: "workbook or tab not found"}.get(r.status_code, "")
            raise WorkbookError(f"Graph {method} {path.split('?')[0][-80:]} failed: {r.status_code} {hint}".strip())
        return r.json() if r.content else {}

    def open(self) -> "WorkbookClient":
        item = self._call("GET", f"/shares/{share_id(self.url)}/driveItem?$select=id,name,webUrl,parentReference")
        drive = (item.get("parentReference") or {}).get("driveId")
        if not drive or not item.get("id"):
            raise WorkbookError("Could not find the workbook from WEEKLY_STATUS_WORKBOOK_URL")
        self.base = f"/drives/{drive}/items/{item['id']}/workbook"
        self.web_url, self.name = item.get("webUrl", ""), item.get("name", "")
        return self

    def sheets(self) -> List[str]:
        data = self._call("GET", f"{self.base}/worksheets?$select=name,position")
        return [s["name"] for s in sorted(data.get("value", []), key=lambda s: s.get("position", 0))]

    def _sheet(self, name: str) -> str:
        return f"{self.base}/worksheets/{quote(name, safe='')}"

    def headers(self, sheet: str) -> List[str]:
        data = self._call("GET", f"{self._sheet(sheet)}/usedRange(valuesOnly=true)?$select=values")
        values = data.get("values") or [[]]
        return [str(v or "").strip() for v in values[0]]

    def latest_headers(self) -> List[str]:
        """Header row of the newest tab that looks like a status report (has a 'Project Name' column)."""
        for name in reversed(self.sheets()):
            try:
                h = self.headers(name)
            except WorkbookError:
                continue
            if any(normalize(x) == "project name" for x in h):
                self.latest_tab = name
                return h
        return []

    def add_tab(self, name: str, columns: Sequence[str], rows: Sequence[Sequence], widths=None) -> str:
        """Create tab `name` with a header row and the rows. Returns 'added' or 'exists' (then nothing is changed)."""
        name = tab_name(name)
        existing = self.sheets()
        if name in existing:
            return "exists"
        self._call("POST", f"{self.base}/worksheets/add", json={"name": name})
        sheet = self._sheet(name)
        if self.latest_tab in existing:      # right after the newest week, not after summary tabs at the end
            try:
                self._call("PATCH", sheet, json={"position": existing.index(self.latest_tab) + 1})
            except WorkbookError as exc:
                logger.warning(f"Tab left at the end of the workbook: {exc}")
        last = col_letter(len(columns))
        values = [list(columns)] + [["" if v is None else v for v in r] for r in rows]
        self._call("PATCH", f"{sheet}/range(address='A1:{last}{len(values)}')", json={"values": values})
        try:                                # looks only; a failure here does not undo the data
            self._call("PATCH", f"{sheet}/range(address='A1:{last}1')/format/fill", json={"color": "#4CAF50"})
            self._call("PATCH", f"{sheet}/range(address='A1:{last}1')/format/font",
                       json={"bold": True, "color": "#FFFFFF"})
            self._call("PATCH", f"{sheet}/range(address='A1:{last}{len(values)}')/format",
                       json={"wrapText": True, "verticalAlignment": "Top"})
            for i, c in enumerate(columns, start=1):
                w = (widths or {}).get(c)
                if w:
                    col = col_letter(i)
                    self._call("PATCH", f"{sheet}/range(address='{col}:{col}')/format", json={"columnWidth": w * 6})
        except WorkbookError as exc:
            logger.warning(f"Workbook formatting skipped: {exc}")
        return "added"
