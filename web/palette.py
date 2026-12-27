"""What the command palette can find: vehicles, pages and a few actions.

The page asks for this the first time the palette opens and searches it in the
browser, so typing never waits for the network.
"""

import hashlib
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from web import auth
from web.pages import load_fleet, nav_for, templates, today

router = APIRouter(include_in_schema=False)

# Other words people try for a page, beside the one in the nav.
_ALSO = {"dashboard": "home overview", "fleet": "vehicles list",
         "timeline": "upcoming expiries", "costs": "spend money",
         "users": "users accounts access approve email recipients"}

_ACTIONS = (
    {"label": "Add vehicle", "url": "/vehicles/new", "icon": "plus", "also": "new create"},
    {"label": "Calendar link", "url": "/calendar", "icon": "calendar",
     "also": "subscribe ics apple google"},
    {"label": "Connections", "url": "/connections", "icon": "plug",
     "also": "claude ai assistant mcp connect oauth"},
    {"label": "Download fleet as CSV", "url": "/fleet.csv", "icon": "download",
     "also": "export spreadsheet excel"},
    {"label": "Use light theme", "theme": "light", "icon": "sun", "also": "switch appearance"},
    {"label": "Use dark theme", "theme": "dark", "icon": "moon",
     "also": "switch appearance night"},
    {"label": "Use system theme", "theme": "system", "icon": "system",
     "also": "switch appearance automatic"},
)


def account_key(user: dict[str, Any]) -> str:
    """Marks whose recent vehicles a browser tab holds, without naming them."""
    return hashlib.sha256(f"{user.get('mode')}:{user['sub']}".encode()).hexdigest()[:16]


templates.env.globals["account_key"] = account_key


@router.get("/palette.json")
def palette(user: dict = Depends(auth.require_approved)):
    vehicles = [
        {
            "name": row["nickname"],
            "reg": row["registration_number"],
            "owner": row["owner_name"],
            "status": "archived" if row["archived"] else row["worst"],
            "url": f"/vehicles/{quote(row['registration_number'], safe='')}",
        }
        for row in load_fleet(today(), include_archived=True)
    ]
    # Findable, but never ahead of a vehicle still on the road.
    vehicles.sort(key=lambda v: v["status"] == "archived")
    return JSONResponse(
        {
            "vehicles": vehicles,
            "pages": [{"label": label, "url": url, "icon": key, "also": _ALSO.get(key, "")}
                      for key, url, label in nav_for(user)],
            "actions": _ACTIONS,
        },
        headers={"Cache-Control": "no-store"},
    )
