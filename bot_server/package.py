"""
Builds the Teams app package (a zip with manifest.json and two icons) that people install in Teams:
Teams > Apps > Manage your apps > Upload an app (or the admin adds it to the org's app catalog).

    python main.py teams-app-package [--out FILE] [--version 1.0.0]

Needs BOT_APP_ID in .env (no secrets go into the package). BOT_APP_WEBSITE sets the developer links
(default https://www.lstconsultancy.com). Increase --version when the package changes, then upload it again.
"""

import json
import os
import struct
import zipfile
import zlib
from typing import List, Tuple

from services.teams_bot import APP_NAME, bot_app_id

ACCENT = (0x1F, 0x3A, 0x5F)           # LST navy
GLYPHS = {
    "L": ["10000", "10000", "10000", "10000", "10000", "10000", "11111"],
    "S": ["01111", "10000", "10000", "01110", "00001", "00001", "11110"],
    "T": ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
}


def _png(width: int, height: int, pixels: List[List[Tuple[int, int, int, int]]]) -> bytes:
    """RGBA pixels -> PNG bytes (standard library only)."""
    raw = b"".join(b"\x00" + b"".join(bytes(p) for p in row) for row in pixels)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _draw(size: int, text: str, scale: int, fg, bg) -> bytes:
    cols = len(text) * 6 - 1
    left, top = (size - cols * scale) // 2, (size - 7 * scale) // 2
    pixels = [[bg] * size for _ in range(size)]
    for i, ch in enumerate(text):
        for r, line in enumerate(GLYPHS[ch]):
            for c, bit in enumerate(line):
                if bit == "1":
                    for y in range(top + r * scale, top + (r + 1) * scale):
                        for x in range(left + (i * 6 + c) * scale, left + (i * 6 + c + 1) * scale):
                            pixels[y][x] = fg
    return _png(size, size, pixels)


def color_icon() -> bytes:
    return _draw(192, "LST", 8, (255, 255, 255, 255), ACCENT + (255,))


def outline_icon() -> bytes:
    return _draw(32, "L", 4, (255, 255, 255, 255), (0, 0, 0, 0))


def manifest(app_id: str, version: str = "1.0.0", website: str = None, tasksprint: str = None) -> dict:
    """website: privacy / terms links (BOT_APP_WEBSITE, default the company site). tasksprint (TASKSPRINT_URL): the
    "Created by" link on the app's page in Teams and the address in its description, so TaskSprint is one click away."""
    website = (website or os.getenv("BOT_APP_WEBSITE") or "https://www.lstconsultancy.com").rstrip("/")
    if tasksprint is None:
        from config.settings import settings
        tasksprint = getattr(settings, "tasksprint_url", "") or ""
    tasksprint = tasksprint.rstrip("/")
    open_ts = f" Open TaskSprint: {tasksprint}" if tasksprint else ""
    return {
        "$schema": "https://developer.microsoft.com/json-schemas/teams/v1.17/MicrosoftTeams.schema.json",
        "manifestVersion": "1.17",
        "version": version,
        "id": app_id,
        "developer": {"name": "LST Consultancy · TaskSprint" if tasksprint else "LST Consultancy",
                      "websiteUrl": tasksprint or website, "privacyUrl": website, "termsOfUseUrl": website},
        "name": {"short": APP_NAME, "full": f"{APP_NAME} - LST operations agent"},
        "description": {
            "short": "Day plans, timesheet reminders and PM answers from TaskSprint.",
            "full": ("The LST operations agent in Teams. Post your day plan (Project - Task - Hours) and it is saved "
                     "in TaskSprint after you confirm. Day plan, timesheet, description and approval reminders "
                     "arrive in this chat. Project managers can ask about their projects and team in their own "
                     "words: hours, plans, timesheet gaps, idle time and approvals. Send menu for your buttons."
                     + open_ts),
        },
        "icons": {"color": "color.png", "outline": "outline.png"},
        "accentColor": "#%02X%02X%02X" % ACCENT,
        "bots": [{
            "botId": app_id,
            "scopes": ["personal"],
            "supportsFiles": False,
            "isNotificationOnly": False,
            "commandLists": [{"scopes": ["personal"], "commands": [
                {"title": "menu", "description": "Your commands as buttons (team member, PM or management)"},
                {"title": "my tasks", "description": "Your exact project and task names in TaskSprint"},
                {"title": "timesheet", "description": "Fill in and submit today's timesheet"},
                {"title": "my timesheet", "description": "What you logged this week (or: my timesheet last week)"},
                {"title": "team today", "description": "PMs: who planned what today on your projects"},
                {"title": "management report", "description": "Management: last week's management report"},
            ]}],
        }],
        "permissions": ["identity", "messageTeamMembers"],
        "validDomains": [],
    }


def build(out: str = None, version: str = "1.0.0", app_id: str = None) -> str:
    app_id = app_id or bot_app_id()
    if not app_id:
        raise SystemExit("BOT_APP_ID is not set in .env (the Azure Bot's Microsoft App ID).")
    out = out or os.path.join("out", "lst-ops-teams-app.zip")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest(app_id, version), indent=2))
        z.writestr("color.png", color_icon())
        z.writestr("outline.png", outline_icon())
    return out
