"""Everything about one day, from every source that can be asked by date.

`day_overview(date)` gathers, concurrently and each with its own error:
    omi         Omi's daily summary and recordings          (conversations module)
    whatsapp    who the user chatted with                    (conversations module)
    activity    steps, heart rate, workouts, sleep           (Open Wearables export)
    food        meals the user mentioned in Omi recordings   (conversations module)
    calendar    appointments                                  (Nextcloud CalDAV)
    places      where the user was                            (locations module)
    photos      photos taken, in time order with where     (PhotoPrism)
    plex        what was watched                              (Plex history)
    health      clinical records dated that day (FHIR), for every family member,
                plus files saved that day in the Nextcloud health folder, per person
    files       other files saved that day in Nextcloud
Sources that are not configured are skipped; a failing source is reported in
`unavailable` and the others still answer. Lists are cut so the result stays
small enough for the model.

`familia-mcp --day-snapshot` (nightly timer) writes the overview of each of the
last days to DAY_SNAPSHOT_DIR as JSON and Markdown, a daily diary of the house.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path, PurePosixPath
from typing import Annotated, Any
from urllib.parse import quote, unquote, urlsplit
from zoneinfo import ZoneInfo

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .config import NextcloudConfig
from .nextcloud import ssl_context

logger = logging.getLogger("familia_mcp.day")

SOURCE_TIMEOUT_S = 25.0
MAX_ITEMS = 15
MAX_TEXT = 2000
DEFAULT_HEALTH_FOLDER = "Documents/salud"
DEFAULT_EXCLUDE = ("Notes", "Joplin", "backup", "locks", "Maps", "Bookmarks Backups", "Documents/salud/FHIR")
DEFAULT_EXCLUDE_EXT = ("jpg", "jpeg", "png", "heic", "gif", "webp", "mp4", "mov", "gpx", "crypt14", "crypt15")
DEFAULT_SNAPSHOT_DIR = "/var/lib/familia-mcp/days"


def _csv(value: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    return tuple(p.strip().strip("/") for p in value.split(",") if p.strip())


@dataclass(frozen=True)
class DayConfig:
    health_folder: str = DEFAULT_HEALTH_FOLDER
    exclude: tuple[str, ...] = DEFAULT_EXCLUDE
    exclude_ext: tuple[str, ...] = DEFAULT_EXCLUDE_EXT
    snapshot_dir: str = DEFAULT_SNAPSHOT_DIR

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "DayConfig":
        return cls(
            health_folder=(env.get("DAY_HEALTH_FOLDER") or DEFAULT_HEALTH_FOLDER).strip().strip("/"),
            exclude=_csv(env.get("DAY_FILES_EXCLUDE"), DEFAULT_EXCLUDE),
            exclude_ext=tuple(e.lower().lstrip(".") for e in _csv(env.get("DAY_FILES_EXCLUDE_EXT"), DEFAULT_EXCLUDE_EXT)),
            snapshot_dir=(env.get("DAY_SNAPSHOT_DIR") or DEFAULT_SNAPSHOT_DIR).strip(),
        )


# --------------------------------------------------------------------------
# Files saved on a day (Nextcloud WebDAV SEARCH on upload time, read-only)
# --------------------------------------------------------------------------
_NS = {"d": "DAV:", "oc": "http://owncloud.org/ns", "nc": "http://nextcloud.org/ns"}


class NextcloudFiles:
    """SEARCH only, under the user's files; never reads or changes file contents."""

    def __init__(self, cfg: NextcloudConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.user = cfg.user
        self.tz = ZoneInfo(cfg.timezone)
        self.root = f"/files/{cfg.user}"
        self.prefix = f"/remote.php/dav/files/{quote(cfg.user, safe='')}/"
        self._http = httpx.AsyncClient(base_url=cfg.url, auth=(cfg.user, cfg.app_password),
                                       timeout=cfg.timeout_s, verify=ssl_context(cfg.cert_file),
                                       headers={"User-Agent": "home-mcp"}, transport=transport,
                                       follow_redirects=False)

    def _query(self, start: datetime, end: datetime) -> str:
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<d:searchrequest xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns">
 <d:basicsearch>
  <d:select><d:prop><d:getcontentlength/><d:getcontenttype/><d:resourcetype/><nc:upload_time/></d:prop></d:select>
  <d:from><d:scope><d:href>{self.root}</d:href><d:depth>infinity</d:depth></d:scope></d:from>
  <d:where><d:and>
   <d:gte><d:prop><nc:upload_time/></d:prop><d:literal>{start.isoformat()}</d:literal></d:gte>
   <d:lt><d:prop><nc:upload_time/></d:prop><d:literal>{end.isoformat()}</d:literal></d:lt>
  </d:and></d:where>
  <d:orderby/>
 </d:basicsearch>
</d:searchrequest>"""

    async def saved_on(self, day: date) -> list[dict[str, Any]]:
        start = datetime.combine(day, time.min, self.tz)
        try:
            resp = await self._http.request("SEARCH", "/remote.php/dav/",
                                            content=self._query(start, start + timedelta(days=1)).encode(),
                                            headers={"Content-Type": "text/xml; charset=utf-8"})
        except httpx.HTTPError as exc:
            raise ToolError(f"Nextcloud is not reachable ({type(exc).__name__}).") from exc
        if resp.status_code != 207:
            raise ToolError(f"Nextcloud file search returned HTTP {resp.status_code}.")
        files = []
        for r in ET.fromstring(resp.content).findall("d:response", _NS):
            if r.find(".//d:resourcetype/d:collection", _NS) is not None:
                continue
            href = unquote(urlsplit(r.findtext("d:href", "", _NS)).path)
            if not href.startswith(unquote(self.prefix)):
                continue
            path = href[len(unquote(self.prefix)):]
            try:
                up = datetime.fromtimestamp(int(r.findtext(".//nc:upload_time", "0", _NS)), self.tz)
            except ValueError:
                up = None
            size = r.findtext(".//d:getcontentlength", "", _NS)
            files.append({"path": path, "time": up.strftime("%H:%M") if up else "",
                          "size_kb": round(int(size) / 1024) if size.isdigit() else None})
        return sorted(files, key=lambda f: f["time"])


# --------------------------------------------------------------------------
# The overview
# --------------------------------------------------------------------------
@dataclass
class Sources:
    conversations: Any = None
    nextcloud: Any = None
    locations: Any = None
    photos: Any = None
    plex: Any = None
    fhir: Any = None
    files: NextcloudFiles | None = None
    config: DayConfig = field(default_factory=DayConfig)

    def any(self) -> bool:
        return any(getattr(self, n) is not None for n in
                   ("conversations", "nextcloud", "locations", "photos", "plex", "fhir", "files"))


def _cut_list(items: list, limit: int = MAX_ITEMS) -> dict[str, Any]:
    return {"total": len(items), "items": items[:limit]} if len(items) > limit else {"total": len(items), "items": items}


def _text(value: str, limit: int = MAX_TEXT) -> str:
    value = (value or "").strip()
    return value if len(value) <= limit else value[:limit].rstrip() + " …"


def _drop_empty(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


class DayOverview:
    def __init__(self, sources: Sources):
        self.s = sources

    # ---- one source each ---------------------------------------------------
    async def _omi(self, day: str) -> dict[str, Any] | None:
        conv = self.s.conversations
        d = conv._check(day)
        out: dict[str, Any] = {}
        summary = conv.day_summary(day)
        if summary.get("source") == "omi_daily_summary":
            out["headline"] = summary.get("headline", "")
            out["summary"] = _text(summary.get("summary", ""))
        recordings = conv._omi_recordings(d)
        if recordings:
            out["recordings"] = _cut_list([{"time": r["time"], "title": r["title"]} for r in recordings])
        return _drop_empty(out) or None

    async def _whatsapp(self, day: str) -> dict[str, Any] | None:
        conv = self.s.conversations
        chats = sorted(conv._whatsapp_day(conv._check(day)), key=lambda c: -int(c.get("messages", 0)))
        if not chats:
            return None
        rows = [_drop_empty({"chat": c.get("chat"), "group": bool(c.get("group")) or None,
                             "messages": c.get("messages"), "from": c.get("first"), "to": c.get("last")})
                for c in chats]
        out = _cut_list(rows)
        out["note"] = "WhatsApp is refreshed weekly, so the last days may be missing."
        return out

    async def _activity(self, day: str) -> dict[str, Any] | None:
        conv = self.s.conversations
        data = conv._activity_day(conv._check(day))
        return {k: v for k, v in data.items() if k != "date"} if data else None
    async def _food(self, day: str) -> dict[str, Any] | None:
        conv = self.s.conversations
        data = conv._food_day(conv._check(day))
        if not data or not data.get("meals"):
            return None
        return {"meals": data["meals"][:MAX_ITEMS], "note": "Only what the user said in Omi; may be incomplete."}
    async def _calendar(self, day: str) -> dict[str, Any] | None:
        data = await self.s.nextcloud.agenda(day, 1, None)
        events = [_drop_empty({k: e.get(k) for k in ("title", "start", "end", "all_day", "location")})
                  for e in data.get("events", [])]
        return _cut_list(events) if events else None

    async def _places(self, day: str) -> dict[str, Any] | None:
        data = await self.s.locations.where_was_i(day)
        if not data.get("gps_data") and not data.get("trips_that_day"):
            return None
        out = {k: data[k] for k in ("localities", "stops", "trips_that_day", "first_fix", "last_fix") if data.get(k)}
        for k in ("localities", "stops"):
            if isinstance(out.get(k), list):
                out[k] = out[k][:MAX_ITEMS]
        return out or None

    async def _photos(self, day: str) -> dict[str, Any] | None:
        data = await self.s.photos.day_route(day, MAX_ITEMS)
        if not data.get("count"):
            return None
        return _drop_empty({k: data.get(k) for k in ("count", "photos", "videos", "route", "route_truncated")}
                           | ({"count_is_lower_bound": True} if data.get("count_is_lower_bound") else {}))

    async def _plex(self, day: str) -> dict[str, Any] | None:
        data = await self.s.plex.history_on(day)
        return data if data.get("total_views") else None

    async def _fhir(self, day: str) -> list[dict[str, Any]]:
        from . import fhir as fh

        client = self.s.fhir.client
        patients = {p["id"]: p.get("name") for p in (await self.s.fhir.list_patients())["patients"]}
        kinds = (("Observation", fh.shape_observation, "análisis/medida"),
                 ("DiagnosticReport", fh.shape_diagnostic_report, "informe"),
                 ("Immunization", fh.shape_immunization, "vacuna"),
                 ("DocumentReference", fh.shape_document, "documento"),
                 ("Condition", fh.shape_condition, "diagnóstico"),
                 ("MedicationStatement", fh.shape_medication, "medicación"))
        results = await asyncio.gather(*(client.search(t) for t, _, _ in kinds))
        rows = []
        for (rtype, shape, label), resources in zip(kinds, results):
            for r in resources:
                item = shape(r)
                when = str(item.get("date") or item.get("recorded") or "")
                if not when.startswith(day):
                    continue
                pid = next((ref.split("/", 1)[1] for ref in fh._ref(r) if ref and ref.startswith("Patient/")), None)
                what = item.get("name") or item.get("vaccine") or item.get("title") or item.get("type")
                rows.append(_drop_empty({"person": patients.get(pid), "kind": label, "what": what,
                                         "value": item.get("value"), "unit": item.get("unit"), "flag": item.get("flag")}))
        return rows

    async def _files(self, day: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        cfg = self.s.config
        health_prefix = cfg.health_folder + "/"
        health, other = [], []
        for f in await self.s.files.saved_on(date.fromisoformat(day)):
            p = f["path"]
            if any(p == x or p.startswith(x + "/") for x in cfg.exclude):
                continue
            if PurePosixPath(p).suffix.lower().lstrip(".") in cfg.exclude_ext:
                continue
            if p.startswith(health_prefix):
                rest = p[len(health_prefix):].split("/", 1)
                health.append(_drop_empty({"person": rest[0] if len(rest) == 2 else None,
                                           "file": rest[-1], "time": f["time"]}))
            else:
                other.append(_drop_empty({"path": p, "time": f["time"], "size_kb": f["size_kb"]}))
        return health, other

    # ---- all together -------------------------------------------------------
    async def overview(self, day: str) -> dict[str, Any]:
        try:
            parsed = date.fromisoformat(day)
        except (TypeError, ValueError) as exc:
            raise ToolError("Give the date as YYYY-MM-DD (the user's local day).") from exc
        if parsed > date.today() + timedelta(days=1):
            raise ToolError("That day has not happened yet.")
        jobs: dict[str, Any] = {}
        if self.s.conversations:
            jobs["omi"], jobs["whatsapp"] = self._omi(day), self._whatsapp(day)
            jobs["activity"], jobs["food"] = self._activity(day), self._food(day)
        if self.s.nextcloud:
            jobs["calendar"] = self._calendar(day)
        if self.s.locations:
            jobs["places"] = self._places(day)
        if self.s.photos:
            jobs["photos"] = self._photos(day)
        if self.s.plex:
            jobs["plex"] = self._plex(day)
        if self.s.fhir:
            jobs["health_records"] = self._fhir(day)
        if self.s.files:
            jobs["files"] = self._files(day)
        names = list(jobs)
        results = await asyncio.gather(*(asyncio.wait_for(j, SOURCE_TIMEOUT_S) for j in jobs.values()),
                                       return_exceptions=True)
        out: dict[str, Any] = {"date": day, "weekday": ["lunes", "martes", "miércoles", "jueves", "viernes",
                                                       "sábado", "domingo"][parsed.weekday()]}
        unavailable = []
        health: dict[str, Any] = {}
        for name, res in zip(names, results):
            if isinstance(res, BaseException):
                reason = str(res) if isinstance(res, ToolError) else type(res).__name__
                unavailable.append({"source": name, "reason": reason[:160]})
                continue
            if name == "files":
                health_files, other = res
                if health_files:
                    health["new_files"] = _cut_list(health_files)
                if other:
                    out["files"] = _cut_list(other)
            elif name == "health_records":
                if res:
                    health["records"] = _cut_list(res)
            elif res:
                out[name] = res
        if health:
            out["health"] = health
        if unavailable:
            out["unavailable"] = unavailable
        return out


# --------------------------------------------------------------------------
# Nightly snapshot (diary)
# --------------------------------------------------------------------------
def render_markdown(o: dict[str, Any]) -> str:
    lines = [f"# {o['weekday'].capitalize()} {o['date']}", ""]

    def section(title: str, rows: list[str]) -> None:
        if rows:
            lines.extend([f"## {title}", "", *rows, ""])

    omi = o.get("omi") or {}
    section("Resumen de Omi", ([f"**{omi['headline']}**", ""] if omi.get("headline") else [])
            + ([omi["summary"]] if omi.get("summary") else [])
            + [f"- {r['time']} {r['title']}" for r in (omi.get("recordings") or {}).get("items", [])])
    section("Agenda", [f"- {e.get('start', '')} {e.get('title', '')}" + (f" ({e['location']})" if e.get("location") else "")
                       for e in (o.get("calendar") or {}).get("items", [])])
    places = o.get("places") or {}
    section("Lugares", [f"- {p.get('time', '')} {p.get('place', '')}".strip() for p in places.get("localities", [])])
    section("WhatsApp", [f"- {c.get('chat')}: {c.get('messages')} mensajes ({c.get('from', '')}–{c.get('to', '')})"
                         for c in (o.get("whatsapp") or {}).get("items", [])])
    a = o.get("activity") or {}
    if a:
        hr = a.get("heart_rate") or {}
        rows = [f"- Pasos: {a['steps']}"] if a.get("steps") is not None else []
        for key, label, unit in (("distance_km", "Distancia", "km"), ("active_energy_kcal", "Energía activa", "kcal"),
                                 ("exercise_minutes", "Ejercicio", "min"), ("flights", "Pisos", "")):
            if a.get(key) is not None:
                rows.append(f"- {label}: {a[key]} {unit}".rstrip())
        if hr:
            rows.append(f"- Frecuencia cardíaca: {hr.get('min', '?')}–{hr.get('max', '?')} (media {hr.get('avg', '?')}, reposo {hr.get('resting', '?')})")
        rows += [f"- Entreno: {w.get('type', '')} {w.get('minutes', '')} min" for w in a.get("workouts", [])]
        sl = a.get("sleep") or {}
        if sl:
            rows.append("- Sueño: " + ", ".join(f"{k} {v}" for k, v in sl.items()))
        section("Actividad física", rows)
    section("Comidas (según lo dicho en Omi)", [f"- {m.get('time', '')} {m.get('meal', '')}: {', '.join(m.get('items', []))}".replace("  ", " ")
                                                for m in (o.get("food") or {}).get("meals", [])])
    ph = o.get("photos") or {}
    section("Fotos", [f"- {ph.get('count')} fotos/vídeos"]
            + [f"- {r['from']}" + (f"–{r['to']}" if r["to"] != r["from"] else "") + f" {r.get('place') or 'sin lugar'}: {r['count']}"
               for r in ph.get("route", [])] if ph else [])
    section("Plex", [f"- {v.get('at', '')} {v.get('title', '')} ({v.get('account', '')})"
                     for v in (o.get("plex") or {}).get("views", [])])
    h = o.get("health") or {}
    section("Salud", [f"- {r.get('person', '')}: {r.get('kind')} — {r.get('what', '')}" for r in (h.get("records") or {}).get("items", [])]
            + [f"- {f.get('person', '')}: nuevo fichero {f.get('file')}" for f in (h.get("new_files") or {}).get("items", [])])
    section("Ficheros nuevos en Nextcloud", [f"- {f.get('time', '')} {f.get('path')}" for f in (o.get("files") or {}).get("items", [])])
    section("Sin datos", [f"- {u['source']}: {u['reason']}" for u in o.get("unavailable", [])])
    return "\n".join(lines).rstrip() + "\n"


def write_snapshots(day_overview: DayOverview, snapshot_dir: str, days: int = 7, today: date | None = None) -> list[str]:
    """Write the overview of the last `days` days (yesterday backwards), only when it changed."""
    root = Path(snapshot_dir)
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    written = []
    base = today or date.today()
    dates = [(base - timedelta(days=n)).isoformat() for n in range(1, days + 1)]

    async def collect():
        # One event loop for every day: the modules' HTTP clients keep connections
        # bound to the loop that opened them, so a second asyncio.run would fail.
        return [await day_overview.overview(d) for d in dates]

    for d, o in zip(dates, asyncio.run(collect())):
        folder = root / d[:4]
        folder.mkdir(exist_ok=True, mode=0o700)
        for ext, data in (("json", json.dumps(o, ensure_ascii=False, indent=1) + "\n"), ("md", render_markdown(o))):
            path = folder / f"{d}.{ext}"
            if path.exists() and path.read_text(encoding="utf-8") == data:
                continue
            tmp = path.with_suffix(f".{ext}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.replace(tmp, path)
            written.append(path.name)
    return written


# --------------------------------------------------------------------------
# MCP tool registration
# --------------------------------------------------------------------------
_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)
DayArg = Annotated[str, Field(description="The user's local day as YYYY-MM-DD. Resolve 'ayer', 'el sábado'… from the current date first.")]


def register(server: MCPServer, overview: DayOverview) -> None:
    @server.tool(
        name="day_overview",
        description="Summary of one day from every dated source at once: Omi daily summary and recordings, WhatsApp "
                    "chats, physical activity (steps, heart rate, workouts, sleep), meals mentioned in Omi, calendar, places visited, photos, what was watched on Plex, health records and new files in "
                    "the family health folders (every family member), and other files saved in Nextcloud. Use for "
                    "'resúmeme el día X', '¿qué pasó el sábado?'.",
        annotations=_READ_ONLY,
    )
    async def day_overview(date: DayArg) -> dict[str, Any]:
        return await overview.overview(date)
