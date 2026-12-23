"""Past days and conversations: Omi daily summaries, Omi recordings, WhatsApp chats.

Source: a read-only folder (CONVERSATIONS_ROOT), typically a Samba share of
the household's backup disk, laid out as
    omi/resumenes/YYYY/YYYY-MM-DD.md          Omi daily summary (Markdown)
    omi/conversaciones/YYYY/MM/YYYY-MM-DD_<id>.md   one Omi conversation
    whatsapp/dias/YYYY/YYYY-MM-DD.json        WhatsApp messages of that day, per chat
    actividad/YYYY/YYYY-MM-DD.json            physical activity of that day (Open Wearables)
    comidas/YYYY/YYYY-MM-DD.json              meals the user mentioned in Omi recordings that day
The folder is written elsewhere (familIA's Omi download and WhatsApp export);
this module only reads it, so nothing here can change the archive.

Four tool modules:
    omi_*       what the user did on a day (the daily summary)
    conv_*      who the user talked to on a day and what was said
    activity_*  steps, workouts, heart rate and sleep of a day
    food_*      what the user said he ate on a day
Dates are the household's local day. Omi does not know speakers' names, so
Omi conversations are described by title and summary; WhatsApp chats carry the
contact or group name. Results are cut to stay small enough for the model.
"""
from __future__ import annotations

import ast
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

MAX_TEXT = 6000          # characters of one summary or conversation
MAX_LIST = 40            # chats or recordings listed for one day
MAX_LIST_SUMMARY = 240   # characters of each Omi recording's summary in lists
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).casefold().strip()


def _cut(text: str, limit: int) -> tuple[str, bool]:
    text = (text or "").strip()
    return (text, False) if len(text) <= limit else (text[:limit].rstrip() + " …", True)


def _parse_md(text: str) -> tuple[dict[str, str], str]:
    """Front matter (key: value lines between ---) and the body."""
    meta: dict[str, str] = {}
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                lines = lines[i + 1:]
                break
            key, _, value = line.partition(":")
            value = value.strip()
            try:
                value = str(ast.literal_eval(value)) if value[:1] in "'\"" else value
            except (ValueError, SyntaxError):
                pass
            meta[key.strip()] = value
    return meta, "\n".join(lines).strip()


def _section(body: str, heading: str) -> str:
    m = re.search(rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)", body, re.M | re.S)
    return m.group(1).strip() if m else ""


@dataclass
class Conversations:
    root: Path

    # ------------------------------------------------------------- helpers
    def _check(self, day: str) -> date:
        if not isinstance(day, str) or not _DAY.match(day):
            raise ToolError("Give the date as YYYY-MM-DD (the user's local day).")
        try:
            parsed = date.fromisoformat(day)
        except ValueError as exc:
            raise ToolError("Invalid date.") from exc
        if not self.root.is_dir():
            raise ToolError("The conversation archive is not reachable right now.")
        return parsed

    def _omi_files(self, d: date) -> list[Path]:
        folder = self.root / "omi" / "conversaciones" / f"{d:%Y}" / f"{d:%m}"
        return sorted(folder.glob(f"{d.isoformat()}_*.md")) if folder.is_dir() else []

    def _omi_recordings(self, d: date) -> list[dict[str, Any]]:
        out = []
        for path in self._omi_files(d):
            meta, body = _parse_md(path.read_text(encoding="utf-8", errors="replace"))
            summary, _ = _cut(_section(body, "Resumen"), MAX_LIST_SUMMARY)
            out.append({"id": path.stem.split("_", 1)[-1], "time": meta.get("time", ""),
                        "title": meta.get("title", ""), "summary": summary})
        return sorted(out, key=lambda r: r["time"])

    def _whatsapp_day(self, d: date) -> list[dict[str, Any]]:
        path = self.root / "whatsapp" / "dias" / f"{d:%Y}" / f"{d.isoformat()}.json"
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return []
        return [c for c in data.get("chats", []) if isinstance(c, dict)]

    def _json_day(self, folder: str, d: date) -> dict[str, Any] | None:
        path = self.root / folder / f"{d:%Y}" / f"{d.isoformat()}.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    def _activity_day(self, d: date) -> dict[str, Any] | None:
        return self._json_day("actividad", d)
    def _food_day(self, d: date) -> dict[str, Any] | None:
        return self._json_day("comidas", d)
    def _day_listing(self, d: date) -> dict[str, Any]:
        omi = self._omi_recordings(d)
        chats = sorted(self._whatsapp_day(d), key=lambda c: -int(c.get("messages", 0)))
        wa = [{k: c.get(k) for k in ("chat", "group", "messages", "first", "last")} for c in chats]
        return {
            "omi_recordings": omi[:MAX_LIST], "omi_recordings_total": len(omi),
            "whatsapp_chats": wa[:MAX_LIST], "whatsapp_chats_total": len(wa),
            "notes": ("Omi recordings have unnamed speakers (Yo / Persona N). "
                      "WhatsApp is refreshed weekly, so the last days may be missing."),
        }

    # --------------------------------------------------------------- tools
    def day_summary(self, day: str) -> dict[str, Any]:
        d = self._check(day)
        path = self.root / "omi" / "resumenes" / f"{d:%Y}" / f"{d.isoformat()}.md"
        if path.is_file():
            meta, body = _parse_md(path.read_text(encoding="utf-8", errors="replace"))
            text, cut = _cut(body, MAX_TEXT)
            return {"date": day, "source": "omi_daily_summary", "headline": meta.get("headline", ""),
                    "summary": text, "truncated": cut}
        listing = self._day_listing(d)
        listing.update(date=day, source="no_daily_summary",
                       message="Omi has no daily summary for this day; these are that day's conversations.")
        return listing

    def activity(self, day: str) -> dict[str, Any]:
        data = self._activity_day(self._check(day))
        if not data:
            return {"date": day, "available": False,
                    "message": "No activity data for this day. The iPhone only syncs when the Open Wearables app is "
                               "opened, so recent days may be missing; do not assume zero steps."}
        return {**data, "available": True}
    def food(self, day: str) -> dict[str, Any]:
        data = self._food_day(self._check(day))
        if not data:
            return {"date": day, "available": False,
                    "message": "No meals found in that day's Omi recordings. Omi only captures what was said aloud, "
                               "so this does not mean the user did not eat."}
        return {**data, "available": True,
                "note": "Only what the user said in Omi recordings, extracted automatically; may be incomplete or imprecise."}
    def on_day(self, day: str) -> dict[str, Any]:
        d = self._check(day)
        out = {"date": day}
        out.update(self._day_listing(d))
        return out

    def get(self, day: str, who: str) -> dict[str, Any]:
        d = self._check(day)
        q = _fold(who)
        if not q:
            raise ToolError("Say which conversation: a WhatsApp contact or group, or an Omi id or title.")
        matches: list[tuple[str, Path | dict[str, Any], str]] = []
        for path in self._omi_files(d):
            rid = path.stem.split("_", 1)[-1]
            meta, _ = _parse_md(path.read_text(encoding="utf-8", errors="replace"))
            title = meta.get("title", "")
            if q == _fold(rid) or (q and q in _fold(title)):
                matches.append(("omi", path, title or rid))
        for chat in self._whatsapp_day(d):
            name = str(chat.get("chat", ""))
            if q and q in _fold(name):
                matches.append(("whatsapp", chat, name))
        exact = [m for m in matches if _fold(m[2]) == q]
        if len(exact) == 1:
            matches = exact
        if not matches:
            raise ToolError(f"No conversation matching '{who}' on {day}. Use conv_on_day to list them.")
        if len(matches) > 1:
            return {"date": day, "ambiguous": True,
                    "candidates": [{"source": s, "name": n} for s, _, n in matches[:MAX_LIST]]}
        source, item, name = matches[0]
        if source == "omi":
            meta, body = _parse_md(item.read_text(encoding="utf-8", errors="replace"))
            text, cut = _cut(body, MAX_TEXT)
            return {"date": day, "source": "omi", "title": name, "time": meta.get("time", ""),
                    "place": meta.get("place", ""), "text": text, "truncated": cut}
        text, cut = _cut("\n".join(str(line) for line in item.get("lines", [])), MAX_TEXT)
        return {"date": day, "source": "whatsapp", "chat": name, "group": bool(item.get("group")),
                "messages": item.get("messages"), "text": text, "truncated": cut}


# --------------------------------------------------------------------------
# MCP tool registration
# --------------------------------------------------------------------------
_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)
DayArg = Annotated[str, Field(description="The user's local day as YYYY-MM-DD. Resolve 'ayer', 'el martes'… from the current date first.")]
WhoArg = Annotated[str, Field(description="WhatsApp contact or group name, or an Omi conversation id or title, as returned by conv_on_day.")]


def register_omi(server: MCPServer, conv: Conversations) -> None:
    @server.tool(
        name="omi_day_summary",
        description="What the user did on a past day: Omi's daily summary for that date. If Omi has no summary for "
                    "the day, returns that day's Omi conversations and WhatsApp chats instead.",
        annotations=_READ_ONLY,
    )
    async def omi_day_summary(date: DayArg) -> dict[str, Any]:
        return conv.day_summary(date)


def register_conv(server: MCPServer, conv: Conversations) -> None:
    @server.tool(
        name="conv_on_day",
        description="Conversations the user had on a day and who with: Omi recordings (time, title, short summary; "
                    "speakers are unnamed) and WhatsApp chats (contact or group, number of messages, first and last time).",
        annotations=_READ_ONLY,
    )
    async def conv_on_day(date: DayArg) -> dict[str, Any]:
        return conv.on_day(date)

    @server.tool(
        name="conv_get",
        description="What was said in one conversation on a day: the messages of a WhatsApp chat or the transcript "
                    "of an Omi recording. Long conversations are cut.",
        annotations=_READ_ONLY,
    )
    async def conv_get(date: DayArg, who: WhoArg) -> dict[str, Any]:
        return conv.get(date, who)

def register_activity(server: MCPServer, conv: Conversations) -> None:
    @server.tool(
        name="activity_day",
        description="Physical activity the user recorded on a past day (Open Wearables: iPhone and Apple Watch): steps, "
                    "active energy, distance, flights, exercise and stand minutes, heart rate (min/avg/max/resting), "
                    "workouts and the night's sleep. Use for 'cuántos pasos di', 'cómo dormí', 'hice deporte'.",
        annotations=_READ_ONLY,
    )
    async def activity_day(date: DayArg) -> dict[str, Any]:
        return conv.activity(date)
def register_food(server: MCPServer, conv: Conversations) -> None:
    @server.tool(
        name="food_day",
        description="What the user said he ate on a past day, extracted from his Omi recordings (meal, items, time). "
                    "Only what was mentioned aloud: answer 'según lo que dijiste' and never claim it is complete.",
        annotations=_READ_ONLY,
    )
    async def food_day(date: DayArg) -> dict[str, Any]:
        return conv.food(date)
