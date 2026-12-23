"""omi_* and conv_* tools over a synthetic archive (no real conversations)."""
import asyncio
import json

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from conftest import structured
from familia_mcp import conversations as cv
from familia_mcp.server import build_server

SUMMARY = """---
title: 'Resumen del día 2026-11-28'
date: '2026-11-28'
headline: 'Día de compras'
---

# Resumen del día 2026-11-28

## Resumen

Fuiste al mercado y hablaste de las vacaciones.
"""

OMI_CONV = """---
title: 'Cena con amigos'
date: '2026-11-29'
time: '21:05'
language: 'es'
place: 'Calle Falsa 1'
---

# Cena con amigos

## Resumen

Hablasteis del viaje a la playa.

## Transcripción

- **Yo** (00:01): ¿Vamos en julio?
- **Persona 1** (00:05): Mejor en agosto.
"""

WA_DAY = {"date": "2026-11-29", "chats": [
    {"chat": "José Ejemplo", "group": False, "messages": 2, "first": "10:00", "last": "10:05",
     "lines": ["10:00 José Ejemplo: ¿Comemos?", "10:05 Yo: Vale"]},
    {"chat": "Familia", "group": True, "messages": 5, "first": "09:00", "last": "22:00",
     "lines": ["09:00 Ana Prueba: Buenos días"] * 5},
]}


@pytest.fixture
def root(tmp_path):
    (tmp_path / "omi/resumenes/2026").mkdir(parents=True)
    (tmp_path / "omi/resumenes/2026/2026-11-28.md").write_text(SUMMARY, encoding="utf-8")
    (tmp_path / "omi/conversaciones/2026/11").mkdir(parents=True)
    (tmp_path / "omi/conversaciones/2026/11/2026-11-29_abc123.md").write_text(OMI_CONV, encoding="utf-8")
    (tmp_path / "whatsapp/dias/2026").mkdir(parents=True)
    (tmp_path / "whatsapp/dias/2026/2026-11-29.json").write_text(json.dumps(WA_DAY), encoding="utf-8")
    (tmp_path / "actividad/2026").mkdir(parents=True)
    (tmp_path / "actividad/2026/2026-11-29.json").write_text(json.dumps({"date": "2026-11-29", "steps": 8123}), encoding="utf-8")
    (tmp_path / "comidas/2026").mkdir(parents=True)
    (tmp_path / "comidas/2026/2026-11-29.json").write_text(json.dumps(
        {"date": "2026-11-29", "meals": [{"time": "21:05", "meal": "cena", "items": ["pescado"]}]}), encoding="utf-8")
    (tmp_path / "comidas/2026/2026-11-30.json").write_text("{not json", encoding="utf-8")
    return tmp_path


def test_day_with_summary(root):
    out = cv.Conversations(root).day_summary("2026-11-28")
    assert out["source"] == "omi_daily_summary" and out["headline"] == "Día de compras"
    assert "mercado" in out["summary"] and out["truncated"] is False


def test_day_without_summary_falls_back_to_conversations(root):
    out = cv.Conversations(root).day_summary("2026-11-29")
    assert out["source"] == "no_daily_summary"
    assert out["omi_recordings"] == [{"id": "abc123", "time": "21:05", "title": "Cena con amigos",
                                      "summary": "Hablasteis del viaje a la playa."}]
    assert [c["chat"] for c in out["whatsapp_chats"]] == ["Familia", "José Ejemplo"]  # most messages first
    assert "lines" not in out["whatsapp_chats"][0]


def test_on_day_and_empty_day(root):
    c = cv.Conversations(root)
    assert c.on_day("2026-11-29")["whatsapp_chats_total"] == 2
    empty = c.on_day("2026-01-01")
    assert empty["omi_recordings"] == [] and empty["whatsapp_chats"] == []


def test_get_whatsapp_accent_insensitive_and_omi_by_title_or_id(root):
    c = cv.Conversations(root)
    wa = c.get("2026-11-29", "jose")
    assert wa["source"] == "whatsapp" and wa["chat"] == "José Ejemplo" and "¿Comemos?" in wa["text"]
    omi = c.get("2026-11-29", "cena")
    assert omi["source"] == "omi" and omi["place"] == "Calle Falsa 1" and "Mejor en agosto" in omi["text"]
    assert c.get("2026-11-29", "ABC123")["title"] == "Cena con amigos"


def test_get_ambiguous_and_missing(root):
    c = cv.Conversations(root)
    (root / "omi/conversaciones/2026/11/2026-11-29_zzz.md").write_text(
        OMI_CONV.replace("Cena con amigos", "Cena de empresa"), encoding="utf-8")
    out = c.get("2026-11-29", "cena")
    assert out["ambiguous"] is True and len(out["candidates"]) == 2
    with pytest.raises(ToolError, match="No conversation"):
        c.get("2026-11-29", "nadie")


def test_long_text_is_cut(root):
    day = dict(WA_DAY, chats=[dict(WA_DAY["chats"][0], lines=["x" * 100] * 200)])
    (root / "whatsapp/dias/2026/2026-11-29.json").write_text(json.dumps(day), encoding="utf-8")
    out = cv.Conversations(root).get("2026-11-29", "José Ejemplo")
    assert out["truncated"] is True and len(out["text"]) <= cv.MAX_TEXT + 2


def test_bad_date_and_unreachable_archive(root, tmp_path):
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        cv.Conversations(root).day_summary("ayer")
    with pytest.raises(ToolError, match="not reachable"):
        cv.Conversations(tmp_path / "missing").on_day("2026-11-29")


def test_tools_registered_only_when_configured(root):
    async def names(env):
        async with Client(build_server(env)) as client:
            return {t.name for t in (await client.list_tools()).tools}

    assert not {"omi_day_summary", "conv_on_day", "conv_get"} & asyncio.run(names({"FAMILIA_MCP_ENV_FILE": "/dev/null"}))
    env = {"FAMILIA_MCP_ENV_FILE": "/dev/null", "CONVERSATIONS_ROOT": str(root)}
    assert {"omi_day_summary", "conv_on_day", "conv_get"} <= asyncio.run(names(env))

    async def call():
        async with Client(build_server(env)) as client:
            return structured(await client.call_tool("conv_get", {"date": "2026-11-29", "who": "familia"}))

    assert asyncio.run(call())["chat"] == "Familia"

def test_activity_and_food(root):
    c = cv.Conversations(root)
    assert c.activity("2026-11-29") == {"date": "2026-11-29", "steps": 8123, "available": True}
    gap = c.activity("2026-11-28")
    assert gap["available"] is False and "do not assume zero" in gap["message"]
    food = c.food("2026-11-29")
    assert food["available"] and food["meals"][0]["items"] == ["pescado"] and "incomplete" in food["note"]
    assert c.food("2026-11-30")["available"] is False  # unreadable file is treated as missing
    assert c.food("2026-11-28")["available"] is False
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        c.activity("ayer")
def test_activity_food_tools_registered(root):
    env = {"FAMILIA_MCP_ENV_FILE": "/dev/null", "CONVERSATIONS_ROOT": str(root)}
    async def call():
        async with Client(build_server(env)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            return names, structured(await client.call_tool("activity_day", {"date": "2026-11-29"}))
    names, res = asyncio.run(call())
    assert {"activity_day", "food_day"} <= names and res["steps"] == 8123
