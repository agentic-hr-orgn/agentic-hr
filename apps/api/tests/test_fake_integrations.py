import uuid

import httpx
import pytest

from app.integrations.base import DriveFile
from app.integrations.factory import (
    get_drive_service,
    get_sheets_service,
)
from tests.isolation_harness import MultiTenantTestContext


@pytest.mark.asyncio
async def test_synthetic_company_profile(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    headers = {"Authorization": f"Bearer {isolation_context.company_a.owner.token}"}
    response = await async_client.get("/api/synthetic/company", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Acme Tech Solutions"
    assert "HR" in data["departments"]
    assert "Engineering" in data["departments"]
    assert len(data["test_accounts"]) == 6
    assert "owner@acme-tech.example" in data["test_accounts"]
    languages = [p["language"] for p in data["policy_documents"]]
    assert "en" in languages
    assert "ur" in languages


@pytest.mark.asyncio
async def test_synthetic_employees(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    headers = {"Authorization": f"Bearer {isolation_context.company_a.owner.token}"}
    response = await async_client.get("/api/synthetic/employees", headers=headers)
    assert response.status_code == 200
    employees = response.json()
    assert len(employees) >= 6
    emails = [e["email"] for e in employees]
    assert "owner@acme-tech.example" in emails
    assert "recruiter@acme-tech.example" in emails
    assert "hm@acme-tech.example" in emails


@pytest.mark.asyncio
async def test_fake_email_service(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    headers = {"Authorization": f"Bearer {isolation_context.company_a.owner.token}"}
    response = await async_client.post(
        "/api/synthetic/test-email",
        headers=headers,
        params={
            "to_email": "candidate1@globex-corp.example",
            "subject": "Interview Scheduled",
            "body": "Welcome to Stage 1 testing.",
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "success"
    assert result["result"]["fake"] is True
    assert result["result"]["details"]["to"] == "candidate1@globex-corp.example"


@pytest.mark.asyncio
async def test_fake_calendar_service(
    async_client: httpx.AsyncClient,
    isolation_context: MultiTenantTestContext,
) -> None:
    headers = {"Authorization": f"Bearer {isolation_context.company_a.owner.token}"}
    response = await async_client.post(
        "/api/synthetic/test-event",
        headers=headers,
        params={"title": "DocuVerify Technical Screening", "minutes_from_now": 30},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "success"
    assert result["result"]["fake"] is True
    assert "meet.google.com" in result["result"]["details"]["hangout_link"]


@pytest.mark.asyncio
async def test_fake_drive_service_direct():
    drive = get_drive_service(uuid.uuid4())
    fake_cv = b"%PDF-1.4 Mock CV Content for DocuVerify OCR"
    uploaded: DriveFile = await drive.upload_file(
        name="candidate_cv.pdf",
        content=fake_cv,
        mime_type="application/pdf",
    )
    assert uploaded.file_id.startswith("fake_file_")
    assert uploaded.name == "candidate_cv.pdf"
    assert uploaded.size_bytes == len(fake_cv)


@pytest.mark.asyncio
async def test_fake_sheets_service_direct():
    sheets = get_sheets_service(uuid.uuid4())
    directory = await sheets.get_employee_directory()
    assert len(directory) >= 6
    assert any(emp["employee_id"] == "EMP-001" for emp in directory)
