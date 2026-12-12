import asyncio

import httpx
import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from conftest import structured
from familia_mcp import fhir as fh
from familia_mcp.config import FhirConfig
from familia_mcp.server import build_server

TOKEN = "fhir-token"
PID = "p-test-001"

PATIENT = {"resourceType": "Patient", "id": PID, "name": [{"given": ["Ana"], "family": "Prueba"}],
           "birthDate": "1980-05-15", "gender": "female"}
OTHER = {"resourceType": "Patient", "id": "p-other", "name": [{"given": ["Luis"], "family": "Otro"}]}
OBS_OLD = {"resourceType": "Observation", "id": "o1", "status": "final", "subject": {"reference": f"Patient/{PID}"},
           "code": {"coding": [{"code": "2339-0", "display": "glucosa"}], "text": "glucosa"},
           "effectiveDateTime": "2024-01-15", "valueQuantity": {"value": 95, "unit": "mg/dL"}}
OBS_NEW = dict(OBS_OLD, id="o2", effectiveDateTime="2025-01-15",
               valueQuantity={"value": 130, "unit": "mg/dL"},
               interpretation=[{"coding": [{"code": "H"}]}])
OBS_OTHER = dict(OBS_OLD, id="o3", subject={"reference": "Patient/p-other"})
CONDITION = {"resourceType": "Condition", "id": "c1", "code": {"text": "Hipertensión"},
             "subject": {"reference": f"Patient/{PID}"}, "recordedDate": "2024-03-10",
             "verificationStatus": {"coding": [{"code": "unconfirmed"}]}}
MEDICATION = {"resourceType": "MedicationStatement", "id": "m1", "subject": {"reference": f"Patient/{PID}"},
              "medicationCodeableConcept": {"text": "Enalapril 10mg"}, "dosage": [{"text": "1 al día"}]}
ALLERGY = {"resourceType": "AllergyIntolerance", "id": "a1", "code": {"text": "Penicilina"},
           "patient": {"reference": f"Patient/{PID}"}, "recordedDate": "2023-06-01",
           "reaction": [{"manifestation": [{"text": "urticaria"}]}]}

DATA = {"Patient": [PATIENT, OTHER], "Observation": [OBS_OLD, OBS_NEW, OBS_OTHER], "Condition": [CONDITION],
        "MedicationStatement": [MEDICATION], "AllergyIntolerance": [ALLERGY], "DiagnosticReport": [],
        "Immunization": [], "DocumentReference": []}


class FakeFhir:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if self.status != 200:
            return httpx.Response(self.status)
        parts = request.url.path.strip("/").split("/")
        assert parts[0] == "fhir" and parts[1] in fh.RESOURCE_TYPES
        rows = DATA[parts[1]]
        if len(parts) == 3:
            hit = [r for r in rows if r["id"] == parts[2]]
            return httpx.Response(200, json=hit[0]) if hit else httpx.Response(404)
        count = int(request.url.params["_count"])
        offset = int(request.url.params["_offset"])
        return httpx.Response(200, json={"resourceType": "Bundle", "total": len(rows),
                                         "entry": [{"resource": r} for r in rows[offset:offset + count]]})


@pytest.fixture
def fake():
    return FakeFhir()


@pytest.fixture
def svc(fake):
    cfg = FhirConfig(url="http://fhir.test", token=TOKEN)
    return fh.Fhir(fh.FhirClient(cfg, transport=httpx.MockTransport(fake.handler)))


def run(coro):
    return asyncio.run(coro)


def test_config_disabled_and_validated():
    assert FhirConfig.from_env({}) is None
    assert FhirConfig.from_env({"FHIR_URL": "http://x"}) is None
    with pytest.raises(ValueError):
        FhirConfig.from_env({"FHIR_URL": "fhir:8740", "FHIR_TOKEN": "t"})
    cfg = FhirConfig.from_env({"FHIR_URL": "http://x:8740/", "FHIR_TOKEN": "t"})
    assert cfg.url == "http://x:8740" and cfg.timeout_s == 10.0


def test_list_and_get_patient(svc):
    out = run(svc.list_patients())
    assert out["count"] == 2 and out["patients"][0] == {
        "id": PID, "name": "Ana Prueba", "birth_date": "1980-05-15", "sex": "female"}
    assert run(svc.get_patient(PID))["name"] == "Ana Prueba"
    with pytest.raises(ToolError, match="not found"):
        run(svc.get_patient("p-missing"))


def test_patient_name_from_text_or_parts():
    assert fh.patient_name({"name": [{"text": "Ana Prueba García"}]}) == "Ana Prueba García"
    assert fh.patient_name({"name": [{"text": " ", "given": ["Ana"], "family": "Prueba"}]}) == "Ana Prueba"
    assert fh.patient_name({"name": [{}, {"text": "Luis"}]}) == "Luis"
    assert fh.patient_name({"id": "p-1"}) is None


def test_observations_filtered_sorted_and_limited(svc):
    out = run(svc.observations(PID, 50))
    assert [i["value"] for i in out["items"]] == [130, 95]  # newest first, other patient's excluded
    assert out["items"][0]["flag"] == "H" and out["items"][0]["unit"] == "mg/dL"
    cut = run(svc.observations(PID, 1))
    assert cut["total"] == 2 and cut["count"] == 1 and cut["truncated"] is True


def test_conditions_medications_allergies(svc):
    assert run(svc.conditions(PID))["items"] == [
        {"name": "Hipertensión", "verification": "unconfirmed", "recorded": "2024-03-10"}]
    assert run(svc.medications(PID))["items"][0] == {"name": "Enalapril 10mg", "dosage": "1 al día", "date": None}
    assert run(svc.allergies(PID))["items"][0] == {
        "substance": "Penicilina", "reaction": "urticaria", "recorded": "2023-06-01"}
    assert run(svc.immunizations(PID)) == {"patient_id": PID, "total": 0, "count": 0, "items": []}


def test_summary(svc):
    out = run(svc.summary(PID))
    assert out["patient"]["name"] == "Ana Prueba"
    assert out["conditions"][0]["name"] == "Hipertensión" and out["allergies"][0]["substance"] == "Penicilina"


@pytest.mark.parametrize("bad", ["../Patient", "p-1/../../x", "p 1", "", "p-1?x=y", "a" * 65])
def test_patient_id_is_validated_before_any_request(svc, fake, bad):
    with pytest.raises(ToolError, match="Invalid patient id"):
        run(svc.observations(bad, 5))
    with pytest.raises(ToolError, match="Invalid patient id"):
        run(svc.get_patient(bad))
    assert fake.requests == []


def test_resource_type_allowlist(svc):
    with pytest.raises(ValueError):
        run(svc.client.search("Provenance"))
    with pytest.raises(ValueError):
        run(svc.client.read("Patient/../Observation", PID))


def test_search_follows_pages_and_never_returns_a_partial_list(monkeypatch):
    monkeypatch.setattr(fh, "_PAGE", 2)
    rows = [{"id": f"o{i}"} for i in range(5)]
    calls = {"n": 0, "fail_on": None}

    def handler(request):
        calls["n"] += 1
        if calls["fail_on"] == calls["n"]:
            return httpx.Response(500)
        count, offset = int(request.url.params["_count"]), int(request.url.params["_offset"])
        return httpx.Response(200, json={"total": 5, "entry": [{"resource": r} for r in rows[offset:offset + count]]})

    client = fh.FhirClient(FhirConfig(url="http://x", token=TOKEN), transport=httpx.MockTransport(handler))
    assert [r["id"] for r in run(client.search("Observation"))] == ["o0", "o1", "o2", "o3", "o4"]
    assert calls["n"] == 3
    calls.update(n=0, fail_on=2)  # the second page fails: error, not the first two rows
    with pytest.raises(ToolError, match="HTTP 500"):
        run(client.search("Observation"))


def test_search_stops_on_a_server_that_never_ends(monkeypatch):
    monkeypatch.setattr(fh, "_MAX_PAGES", 3)
    client = fh.FhirClient(
        FhirConfig(url="http://x", token=TOKEN),
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"total": 10**9, "entry": [{"resource": {"id": "x"}}]})),
    )
    with pytest.raises(ToolError, match="more than 3 pages"):
        run(client.search("Observation"))


def test_errors_are_tool_errors_not_empty_results(svc, fake):
    for status, msg in ((500, "HTTP 500"), (401, "rejected the token"), (403, "rejected the token")):
        fake.status = status
        with pytest.raises(ToolError, match=msg):
            run(svc.allergies(PID))
        with pytest.raises(ToolError, match=msg):
            run(svc.get_patient(PID))


def test_unreachable_is_tool_error():
    def boom(request):
        raise httpx.ConnectError("down")

    svc = fh.Fhir(fh.FhirClient(FhirConfig(url="http://x", token=TOKEN), transport=httpx.MockTransport(boom)))
    with pytest.raises(ToolError, match="not reachable"):
        run(svc.conditions(PID))


def test_tools_registered_through_mcp(tmp_path, fake):
    env = {"FAMILIA_MCP_ENV_FILE": str(tmp_path / "none.env"), "FHIR_URL": "http://fhir.test", "FHIR_TOKEN": TOKEN}
    server = build_server(env, fhir_transport=httpx.MockTransport(fake.handler))

    async def go():
        async with Client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) - {"day_overview"} == {
                "fhir_list_patients", "fhir_get_patient", "fhir_observations", "fhir_diagnostic_reports",
                "fhir_conditions", "fhir_medications", "fhir_allergies", "fhir_immunizations",
                "fhir_documents", "fhir_summary"}
            assert all(t.annotations.read_only_hint for t in tools.values())
            ok = structured(await client.call_tool("fhir_conditions", {"patient_id": PID}))
            bad = await client.call_tool("fhir_conditions", {"patient_id": "../x"})
            return ok, bad

    ok, bad = asyncio.run(go())
    assert ok["items"][0]["name"] == "Hipertensión"
    assert bad.is_error


def test_module_disabled_without_both_settings(tmp_path):
    async def names(env):
        async with Client(build_server({"FAMILIA_MCP_ENV_FILE": str(tmp_path / "none.env"), **env})) as c:
            return {t.name for t in (await c.list_tools()).tools}

    assert asyncio.run(names({"FHIR_URL": "http://fhir.test"})) == set()
