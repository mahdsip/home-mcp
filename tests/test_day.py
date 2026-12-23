"""day_overview with fake sources (no real data, no network)."""
import asyncio
import json
from datetime import date

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from familia_mcp import day as dy
from familia_mcp.config import NextcloudConfig

DAY = "2026-11-29"


class FakeConv:
    def _check(self, d):
        return date.fromisoformat(d)

    def day_summary(self, d):
        return {"source": "omi_daily_summary", "headline": "Día tranquilo", "summary": "Paseo y cena."}

    def _omi_recordings(self, d):
        return [{"id": "a", "time": "21:05", "title": "Cena", "summary": "x"}]

    def _whatsapp_day(self, d):
        return [{"chat": "Familia", "group": True, "messages": 3, "first": "09:00", "last": "22:00", "lines": ["…"]},
                {"chat": "José", "group": False, "messages": 8, "first": "10:00", "last": "10:30", "lines": ["…"]}]


    def _activity_day(self, d):
        return {"date": d, "steps": 6844, "distance_km": 4.93, "heart_rate": {"min": 56, "max": 93, "avg": 66, "resting": 57},
                "workouts": [{"type": "running", "minutes": 30}]}
    def _food_day(self, d):
        return {"date": d, "meals": [{"time": "14:10", "meal": "comida", "items": ["lentejas", "fruta"]}]}
class FakeNextcloud:
    async def agenda(self, start, days, calendar):
        assert (start, days) == (DAY, 1)
        return {"events": [{"title": "Dentista", "start": "2026-11-29 17:00", "end": "2026-11-29 18:00",
                            "calendar": "Casa", "notes": "privado"}]}


class FakeLocations:
    async def where_was_i(self, d):
        return {"date": d, "gps_data": True, "first_fix": "08:00", "last_fix": "23:00",
                "localities": [{"place": "Madrid", "time": "08:00"}], "time_zones": ["Europe/Madrid"]}


class FakePhotos:
    async def day_route(self, d, max_stretches):
        assert d == DAY
        return {"count": 12, "photos": 11, "videos": 1, "count_is_lower_bound": False,
                "route": [{"from": "10:05", "to": "10:40", "place": "Retiro, Madrid", "count": 9},
                          {"from": "13:10", "to": "13:10", "place": "Sol, Madrid", "count": 3}]}


class FakePlex:
    async def history_on(self, d):
        return {"total_views": 1, "views": [{"title": "Película", "account": "Familia", "at": "21:00"}]}


class Broken:
    async def where_was_i(self, d):
        raise ToolError("Locations index is not built yet.")


FHIR_DATA = {
    "Patient": [{"resourceType": "Patient", "id": "p1", "name": [{"given": ["Ana"], "family": "Prueba"}]}],
    "Observation": [
        {"resourceType": "Observation", "id": "o1", "subject": {"reference": "Patient/p1"},
         "code": {"text": "glucosa"}, "effectiveDateTime": f"{DAY}T09:00:00", "valueQuantity": {"value": 95, "unit": "mg/dL"}},
        {"resourceType": "Observation", "id": "o2", "subject": {"reference": "Patient/p1"},
         "code": {"text": "colesterol"}, "effectiveDateTime": "2025-01-01"}],
    "Immunization": [{"resourceType": "Immunization", "id": "i1", "patient": {"reference": "Patient/p1"},
                      "vaccineCode": {"text": "Gripe"}, "occurrenceDateTime": DAY}],
}


class FakeFhirClient:
    async def search(self, resource_type):
        return FHIR_DATA.get(resource_type, [])


class FakeFhir:
    client = FakeFhirClient()

    async def list_patients(self):
        return {"patients": [{"id": "p1", "name": "Ana Prueba"}]}


SEARCH_REPLY = """<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns">
 <d:response><d:href>/remote.php/dav/files/ana/Documents/salud/ana/informe%20analitica.pdf</d:href>
  <d:propstat><d:prop><d:getcontentlength>2048</d:getcontentlength><nc:upload_time>1795939200</nc:upload_time>
  <d:resourcetype/></d:prop></d:propstat></d:response>
 <d:response><d:href>/remote.php/dav/files/ana/Documents/salud/FHIR/x.fhir.json</d:href>
  <d:propstat><d:prop><nc:upload_time>1795939200</nc:upload_time><d:resourcetype/></d:prop></d:propstat></d:response>
 <d:response><d:href>/remote.php/dav/files/ana/Documents/Documentaci%C3%B3n/seguro.pdf</d:href>
  <d:propstat><d:prop><d:getcontentlength>1024</d:getcontentlength><nc:upload_time>1795942800</nc:upload_time>
  <d:resourcetype/></d:prop></d:propstat></d:response>
 <d:response><d:href>/remote.php/dav/files/ana/Móvil/IMG_1.jpg</d:href>
  <d:propstat><d:prop><nc:upload_time>1795942800</nc:upload_time><d:resourcetype/></d:prop></d:propstat></d:response>
 <d:response><d:href>/remote.php/dav/files/ana/Notes/nota.md</d:href>
  <d:propstat><d:prop><nc:upload_time>1795942800</nc:upload_time><d:resourcetype/></d:prop></d:propstat></d:response>
 <d:response><d:href>/remote.php/dav/files/ana/Documents/nueva/</d:href>
  <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>
</d:multistatus>"""


@pytest.fixture
def files():
    seen = {}

    def handler(request):
        seen["method"], seen["body"] = request.method, request.content.decode()
        return httpx.Response(207, text=SEARCH_REPLY)

    cfg = NextcloudConfig(url="https://nc.test", user="ana", app_password="x", timezone="Europe/Madrid")
    f = dy.NextcloudFiles(cfg, transport=httpx.MockTransport(handler))
    f.seen = seen
    return f


def overview(files=None, **over):
    src = dy.Sources(conversations=FakeConv(), nextcloud=FakeNextcloud(), locations=FakeLocations(),
                     photos=FakePhotos(), plex=FakePlex(), fhir=FakeFhir(), files=files)
    for k, v in over.items():
        setattr(src, k, v)
    return dy.DayOverview(src)


def run(coro):
    return asyncio.run(coro)


def test_every_source_together(files):
    o = run(overview(files).overview(DAY))
    assert o["weekday"] == "domingo"
    assert o["omi"]["headline"] == "Día tranquilo" and o["omi"]["recordings"]["items"][0]["title"] == "Cena"
    assert [c["chat"] for c in o["whatsapp"]["items"]] == ["José", "Familia"]
    assert "lines" not in o["whatsapp"]["items"][0]
    assert o["calendar"]["items"] == [{"title": "Dentista", "start": "2026-11-29 17:00", "end": "2026-11-29 18:00"}]
    assert o["places"]["localities"][0]["place"] == "Madrid" and o["photos"]["count"] == 12
    assert o["photos"]["route"][0] == {"from": "10:05", "to": "10:40", "place": "Retiro, Madrid", "count": 9}
    assert "count_is_lower_bound" not in o["photos"]
    assert o["plex"]["views"][0]["title"] == "Película"
    records = o["health"]["records"]["items"]
    assert {r["what"] for r in records} == {"glucosa", "Gripe"} and all(r["person"] == "Ana Prueba" for r in records)
    assert o["health"]["new_files"]["items"] == [{"person": "ana", "file": "informe analitica.pdf", "time": "09:00"}]
    assert o["files"]["items"] == [{"path": "Documents/Documentación/seguro.pdf", "time": "10:00", "size_kb": 1}]
    assert o["activity"]["steps"] == 6844 and "date" not in o["activity"]
    assert o["food"]["meals"][0]["items"] == ["lentejas", "fruta"] and "Omi" in o["food"]["note"]
    assert "unavailable" not in o
    assert files.seen["method"] == "SEARCH" and "upload_time" in files.seen["body"]
    assert "2026-11-29T00:00:00+01:00" in files.seen["body"]
    assert len(json.dumps(o, ensure_ascii=False)) < 7000


def test_failing_and_missing_sources(files):
    o = run(overview(files, locations=Broken(), plex=None, fhir=None).overview(DAY))
    assert o["unavailable"] == [{"source": "places", "reason": "Locations index is not built yet."}]
    assert "plex" not in o and "records" not in o.get("health", {})


def test_bad_dates():
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        run(overview().overview("ayer"))
    with pytest.raises(ToolError, match="not happened"):
        run(overview().overview("2999-01-01"))


def test_snapshots_written_once(tmp_path, files):
    ov = overview(files)
    written = dy.write_snapshots(ov, str(tmp_path / "days"), days=2, today=date(2026, 11, 30))
    assert sorted(written) == ["2026-11-28.json", "2026-11-28.md", "2026-11-29.json", "2026-11-29.md"]
    md = (tmp_path / "days/2026/2026-11-29.md").read_text(encoding="utf-8")
    assert md.startswith("# Domingo 2026-11-29") and "Dentista" in md and "Ana Prueba: vacuna — Gripe" in md
    assert "- 10:05–10:40 Retiro, Madrid: 9" in md and "- 13:10 Sol, Madrid: 3" in md
    assert "- Pasos: 6844" in md and "Frecuencia cardíaca: 56–93 (media 66, reposo 57)" in md
    assert "- Entreno: running 30 min" in md and "- 14:10 comida: lentejas, fruta" in md
    assert (tmp_path / "days").stat().st_mode & 0o777 == 0o700
    assert dy.write_snapshots(ov, str(tmp_path / "days"), days=2, today=date(2026, 11, 30)) == []


def test_config_from_env():
    cfg = dy.DayConfig.from_env({"DAY_FILES_EXCLUDE": "A, B/c", "DAY_FILES_EXCLUDE_EXT": ".PDF"})
    assert cfg.exclude == ("A", "B/c") and cfg.exclude_ext == ("pdf",) and cfg.health_folder == "Documents/salud"


def test_snapshots_use_one_event_loop(tmp_path):
    loops = set()

    class LoopPlex:
        async def history_on(self, d):
            loops.add(id(asyncio.get_running_loop()))
            return {"total_views": 0}

    ov = dy.DayOverview(dy.Sources(plex=LoopPlex()))
    dy.write_snapshots(ov, str(tmp_path / "days"), days=3, today=date(2026, 11, 30))
    assert len(loops) == 1
