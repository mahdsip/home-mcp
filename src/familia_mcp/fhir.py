"""FHIR module: read-only access to a patient's clinical records.

Talks to a FHIR R4 REST server (`<FHIR_URL>/fhir/<ResourceType>`) with a Bearer
token. Patients are identified by their opaque FHIR id (`p-<hex>`), never by
name; `fhir_list_patients` returns the ids.

Safety: the client only issues `GET` requests, only for the resource types in
`RESOURCE_TYPES`, and a patient id must match `PATIENT_ID_RE` before it is
placed in a URL path. A failed request is a tool error, never an empty
result: "the server could not be reached" must not read as "no allergies".

Tool descriptions and errors are in English (they are read by the model, not
by the user); the orchestrator answers in the user's language.
"""

from __future__ import annotations

import asyncio
import re
from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .config import FhirConfig

RESOURCE_TYPES = frozenset({
    "Patient", "Observation", "DiagnosticReport", "Condition", "MedicationStatement",
    "AllergyIntolerance", "Immunization", "DocumentReference",
})
PATIENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_PAGE = 500  # resources per request (the server caps a page at 1000)
_MAX_PAGES = 40  # hard stop against a server that never reports the end
DEFAULT_LIMIT = 50


# --------------------------------------------------------------------------
# HTTP client
# --------------------------------------------------------------------------
class FhirClient:
    def __init__(self, cfg: FhirConfig, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(
            base_url=cfg.url,
            timeout=cfg.timeout_s,
            headers={"Authorization": f"Bearer {cfg.token}", "Accept": "application/fhir+json"},
            transport=transport,
        )

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        try:
            resp = await self._http.get(path, params=params)
        except httpx.HTTPError as exc:
            raise ToolError(f"The FHIR server is not reachable ({type(exc).__name__}).") from exc
        if resp.status_code in (401, 403):
            raise ToolError("The FHIR server rejected the token.")
        return resp

    @staticmethod
    def _json(resp: httpx.Response) -> dict[str, Any]:
        if resp.status_code >= 400:
            raise ToolError(f"The FHIR server returned HTTP {resp.status_code}.")
        try:
            body = resp.json()
        except ValueError as exc:
            raise ToolError("The FHIR server returned a non-JSON response.") from exc
        if not isinstance(body, dict):
            raise ToolError("The FHIR server returned an unexpected response.")
        return body

    async def read(self, resource_type: str, rid: str) -> dict[str, Any] | None:
        """One resource, or None if it does not exist (404)."""
        _check_type(resource_type)
        _check_id(rid)
        resp = await self._get(f"/fhir/{resource_type}/{rid}")
        if resp.status_code == 404:
            return None
        return self._json(resp)

    async def search(self, resource_type: str) -> list[dict[str, Any]]:
        """Every resource of a type, following `_offset` pages. Raises rather
        than return a partial list, so truncated data is never shown as complete."""
        _check_type(resource_type)
        resources: list[dict[str, Any]] = []
        offset = 0
        for _ in range(_MAX_PAGES):
            bundle = self._json(await self._get(f"/fhir/{resource_type}", {"_count": _PAGE, "_offset": offset}))
            page = [e["resource"] for e in bundle.get("entry") or [] if isinstance(e.get("resource"), dict)]
            resources.extend(page)
            offset += _PAGE
            if not page or offset >= int(bundle.get("total") or 0):
                return resources
        raise ToolError(f"The FHIR server returned more than {_MAX_PAGES} pages of {resource_type}.")


def _check_type(resource_type: str) -> None:
    if resource_type not in RESOURCE_TYPES:
        raise ValueError(f"resource type {resource_type!r} is not allowed")


def _check_id(rid: str) -> str:
    if not isinstance(rid, str) or not PATIENT_ID_RE.fullmatch(rid):
        raise ToolError("Invalid patient id. Use an id returned by fhir_list_patients.")
    return rid


# --------------------------------------------------------------------------
# Resource shaping
# --------------------------------------------------------------------------
def _concept(cc: dict[str, Any] | None) -> str | None:
    """Readable text of a CodeableConcept."""
    cc = cc or {}
    if cc.get("text"):
        return cc["text"]
    for coding in cc.get("coding") or []:
        if coding.get("display") or coding.get("code"):
            return coding.get("display") or coding.get("code")
    return None


def _first_code(cc: dict[str, Any] | None) -> str | None:
    for coding in (cc or {}).get("coding") or []:
        if coding.get("code"):
            return coding["code"]
    return None


def _ref(resource: dict[str, Any]) -> set[str]:
    return {(resource.get(k) or {}).get("reference") for k in ("subject", "patient")}


def _date(r: dict[str, Any], *keys: str) -> str | None:
    for k in keys:
        v = r.get(k)
        if isinstance(v, dict):
            v = v.get("start")
        if v:
            return v
    return None


def patient_name(resource: dict[str, Any]) -> str | None:
    for name in resource.get("name") or []:
        # `text` is the whole name as written; fall back to given + family parts.
        full = (name.get("text") or "").strip() or f"{' '.join(name.get('given') or [])} {name.get('family') or ''}".strip()
        if full:
            return full
    return None


def shape_patient(r: dict[str, Any]) -> dict[str, Any]:
    return {"id": r.get("id"), "name": patient_name(r), "birth_date": r.get("birthDate"), "sex": r.get("gender")}


def shape_observation(r: dict[str, Any]) -> dict[str, Any]:
    qty = r.get("valueQuantity") or {}
    value = qty.get("value")
    if value is None:
        value = r.get("valueString") or _concept(r.get("valueCodeableConcept"))
    flag = next((c.get("code") for i in r.get("interpretation") or [] for c in i.get("coding") or []
                 if c.get("code") in ("H", "L", "HH", "LL")), None)
    return {"name": _concept(r.get("code")), "value": value, "unit": qty.get("unit"), "flag": flag,
            "date": _date(r, "effectiveDateTime", "effectivePeriod"), "status": r.get("status")}


def shape_diagnostic_report(r: dict[str, Any]) -> dict[str, Any]:
    return {"name": _concept(r.get("code")), "status": r.get("status"), "result_count": len(r.get("result") or []),
            "date": _date(r, "effectiveDateTime", "effectivePeriod")}


def shape_condition(r: dict[str, Any]) -> dict[str, Any]:
    return {"name": _concept(r.get("code")), "verification": _first_code(r.get("verificationStatus")),
            "recorded": r.get("recordedDate")}


def shape_medication(r: dict[str, Any]) -> dict[str, Any]:
    name = _concept(r.get("medicationCodeableConcept")) or (r.get("medicationReference") or {}).get("display")
    dose = next((d.get("text") or d.get("patientInstruction") for d in r.get("dosage") or []
                 if d.get("text") or d.get("patientInstruction")), None)
    return {"name": name, "dosage": dose, "date": _date(r, "effectiveDateTime", "effectivePeriod")}


def shape_allergy(r: dict[str, Any]) -> dict[str, Any]:
    manifestations = [m for rx in r.get("reaction") or [] for m in rx.get("manifestation") or []]
    return {"substance": _concept(r.get("code")),
            "reaction": _concept(manifestations[0]) if manifestations else None,
            "recorded": _date(r, "recordedDate", "onsetDateTime")}


def shape_immunization(r: dict[str, Any]) -> dict[str, Any]:
    return {"vaccine": _concept(r.get("vaccineCode")), "date": _date(r, "occurrenceDateTime", "occurrenceString")}


def shape_document(r: dict[str, Any]) -> dict[str, Any]:
    attachment = next((c.get("attachment") or {} for c in r.get("content") or []), {})
    return {"type": _concept(r.get("type")), "title": attachment.get("title") or attachment.get("url"),
            "date": _date(r, "date", "indexed")}


def _newest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: r.get("date") or r.get("recorded") or "", reverse=True)


# --------------------------------------------------------------------------
# Domain logic
# --------------------------------------------------------------------------
class Fhir:
    def __init__(self, client: FhirClient):
        self.client = client

    async def list_patients(self) -> dict[str, Any]:
        rows = [shape_patient(r) for r in await self.client.search("Patient")]
        return {"count": len(rows), "patients": rows}

    async def get_patient(self, patient_id: str) -> dict[str, Any]:
        resource = await self.client.read("Patient", _check_id(patient_id))
        if resource is None:
            raise ToolError(f"Patient {patient_id} not found.")
        return shape_patient(resource)

    async def _of_patient(self, resource_type: str, patient_id: str, shape, limit: int | None = None) -> dict[str, Any]:
        _check_id(patient_id)
        ref = f"Patient/{patient_id}"
        rows = [shape(r) for r in await self.client.search(resource_type) if ref in _ref(r)]
        rows = _newest_first(rows)
        out: dict[str, Any] = {"patient_id": patient_id, "total": len(rows)}
        if limit is not None and len(rows) > limit:
            rows, out["truncated"] = rows[:limit], True
        out["count"], out["items"] = len(rows), rows
        return out

    async def observations(self, patient_id: str, limit: int) -> dict[str, Any]:
        return await self._of_patient("Observation", patient_id, shape_observation, limit)

    async def diagnostic_reports(self, patient_id: str, limit: int) -> dict[str, Any]:
        return await self._of_patient("DiagnosticReport", patient_id, shape_diagnostic_report, limit)

    async def conditions(self, patient_id: str) -> dict[str, Any]:
        return await self._of_patient("Condition", patient_id, shape_condition)

    async def medications(self, patient_id: str) -> dict[str, Any]:
        return await self._of_patient("MedicationStatement", patient_id, shape_medication)

    async def allergies(self, patient_id: str) -> dict[str, Any]:
        return await self._of_patient("AllergyIntolerance", patient_id, shape_allergy)

    async def immunizations(self, patient_id: str) -> dict[str, Any]:
        return await self._of_patient("Immunization", patient_id, shape_immunization)

    async def documents(self, patient_id: str, limit: int) -> dict[str, Any]:
        return await self._of_patient("DocumentReference", patient_id, shape_document, limit)

    async def summary(self, patient_id: str) -> dict[str, Any]:
        patient, conditions, medications, allergies = await asyncio.gather(
            self.get_patient(patient_id), self.conditions(patient_id),
            self.medications(patient_id), self.allergies(patient_id),
        )
        return {"patient": patient, "conditions": conditions["items"], "medications": medications["items"],
                "allergies": allergies["items"]}


# --------------------------------------------------------------------------
# MCP tool registration
# --------------------------------------------------------------------------
_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)

PatientArg = Annotated[str, Field(description="Opaque FHIR patient id (e.g. 'p-0123456789abcdef') from fhir_list_patients. Never a name.")]
LimitArg = Annotated[int, Field(ge=1, le=500, description="Maximum items, newest first. 'total' in the result is the full count.")]


def register(server: MCPServer, fhir: Fhir) -> None:
    @server.tool(
        name="fhir_list_patients",
        description="Patients in the clinical records, with their FHIR ids, names and birth dates. Call this first to get the id the other fhir_* tools need.",
        annotations=_READ_ONLY,
    )
    async def fhir_list_patients() -> dict[str, Any]:
        return await fhir.list_patients()

    @server.tool(name="fhir_get_patient", description="Basic data of one patient: name, birth date, sex.", annotations=_READ_ONLY)
    async def fhir_get_patient(patient_id: PatientArg) -> dict[str, Any]:
        return await fhir.get_patient(patient_id)

    @server.tool(
        name="fhir_observations",
        description="Clinical observations of a patient (lab results, vital signs) with value, unit, high/low flag and date, newest first.",
        annotations=_READ_ONLY,
    )
    async def fhir_observations(patient_id: PatientArg, limit: LimitArg = DEFAULT_LIMIT) -> dict[str, Any]:
        return await fhir.observations(patient_id, limit)

    @server.tool(
        name="fhir_diagnostic_reports",
        description="Diagnostic reports of a patient (lab panels, tests): name, status, number of results, date.",
        annotations=_READ_ONLY,
    )
    async def fhir_diagnostic_reports(patient_id: PatientArg, limit: LimitArg = DEFAULT_LIMIT) -> dict[str, Any]:
        return await fhir.diagnostic_reports(patient_id, limit)

    @server.tool(name="fhir_conditions", description="Diagnoses and health problems recorded for a patient.", annotations=_READ_ONLY)
    async def fhir_conditions(patient_id: PatientArg) -> dict[str, Any]:
        return await fhir.conditions(patient_id)

    @server.tool(name="fhir_medications", description="Medication recorded for a patient, with dosage when known.", annotations=_READ_ONLY)
    async def fhir_medications(patient_id: PatientArg) -> dict[str, Any]:
        return await fhir.medications(patient_id)

    @server.tool(name="fhir_allergies", description="Allergies and intolerances recorded for a patient.", annotations=_READ_ONLY)
    async def fhir_allergies(patient_id: PatientArg) -> dict[str, Any]:
        return await fhir.allergies(patient_id)

    @server.tool(name="fhir_immunizations", description="Vaccines administered to a patient, with dates.", annotations=_READ_ONLY)
    async def fhir_immunizations(patient_id: PatientArg) -> dict[str, Any]:
        return await fhir.immunizations(patient_id)

    @server.tool(
        name="fhir_documents",
        description="Original clinical documents (PDFs and similar) filed for a patient: type, title, date. Contents are not returned.",
        annotations=_READ_ONLY,
    )
    async def fhir_documents(patient_id: PatientArg, limit: LimitArg = DEFAULT_LIMIT) -> dict[str, Any]:
        return await fhir.documents(patient_id, limit)

    @server.tool(
        name="fhir_summary",
        description="Clinical summary of a patient in one call: basic data, conditions, medication and allergies.",
        annotations=_READ_ONLY,
    )
    async def fhir_summary(patient_id: PatientArg) -> dict[str, Any]:
        return await fhir.summary(patient_id)
