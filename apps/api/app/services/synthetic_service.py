from app.core.dev_identities import (
    get_candidate1_email,
    get_candidate2_email,
    get_employee_email,
    get_globex_owner_email,
    get_hm_email,
    get_owner_email,
    get_recruiter_email,
)
from app.models.synthetic import CompanyProfile, EmployeeRecord, PolicyDocument

KNOWN_SYNTHETIC_ORGS: frozenset[str] = frozenset({"org_acme_tech_01", "org_globex_corp_02"})


class SyntheticDataService:
    """Provides synthetic datasets for Stage 1 in compliance with docs/synthetic-data-plan.md."""

    @staticmethod
    def has_dataset(clerk_org_id: str) -> bool:
        return clerk_org_id in KNOWN_SYNTHETIC_ORGS

    @staticmethod
    def get_company_profile(clerk_org_id: str = "org_acme_tech_01") -> CompanyProfile:
        if clerk_org_id not in KNOWN_SYNTHETIC_ORGS:
            raise KeyError(f"Unknown synthetic organization '{clerk_org_id}'.")

        policies = [
            PolicyDocument(
                title="Standard Leave Policy (English)",
                language="en",
                category="Leave & Attendance",
                summary="20 annual leaves, 10 sick leaves, 3-day advance notice required.",
            ),
            PolicyDocument(
                title="رخصت کی پالیسی (Urdu Leave Policy)",
                language="ur",
                category="Leave & Attendance",
                summary="سالانہ 20 چھٹیاں، 10 بیماری کی چھٹیاں، پیشگی اطلاع لازمی ہے۔",
            ),
            PolicyDocument(
                title="Attendance & Punctuality Policy",
                language="en",
                category="Attendance",
                summary="Standard working hours: 09:00 - 18:00 with 15 minutes grace period.",
            ),
            PolicyDocument(
                title="Employee Code of Conduct",
                language="en",
                category="Governance",
                summary="Professional ethics, anti-harassment, and confidentiality.",
            ),
            PolicyDocument(
                title="Remote Work Guidelines",
                language="en",
                category="Workplace",
                summary="Hybrid schedule: 2 days remote with manager pre-approval.",
            ),
            PolicyDocument(
                title="Information Security Protocol",
                language="en",
                category="Security",
                summary="Mandatory 2FA, data classification, and device encryption standards.",
            ),
        ]

        if clerk_org_id == "org_globex_corp_02":
            return CompanyProfile(
                name="Globex Corporation",
                domain="globex-corp.example",
                departments=["HR", "Engineering", "Operations"],
                total_employees=12,
                test_accounts=[
                    get_globex_owner_email(),
                    get_candidate1_email(),
                    get_candidate2_email(),
                ],
                policy_documents=policies,
            )

        test_accounts = [
            get_owner_email(),
            get_recruiter_email(),
            get_hm_email(),
            get_employee_email(),
            get_candidate1_email(),
            get_candidate2_email(),
        ]

        return CompanyProfile(
            name="Acme Tech Solutions",
            domain="acmetech.internal",
            departments=["HR", "Engineering", "Sales", "Operations"],
            total_employees=40,
            test_accounts=test_accounts,
            policy_documents=policies,
        )

    @staticmethod
    def get_synthetic_employees(clerk_org_id: str = "org_acme_tech_01") -> list[EmployeeRecord]:
        if clerk_org_id not in KNOWN_SYNTHETIC_ORGS:
            raise KeyError(f"Unknown synthetic organization '{clerk_org_id}'.")

        if clerk_org_id == "org_globex_corp_02":
            return [
                EmployeeRecord(
                    employee_id="GLX-001",
                    name="Globex Owner",
                    email=get_globex_owner_email(),
                    department="Executive",
                    role="Company Owner",
                    status="Active",
                    is_test_account=True,
                ),
                EmployeeRecord(
                    employee_id="GLX-002",
                    name="Candidate One",
                    email=get_candidate1_email(),
                    department="Engineering",
                    role="Software Engineer",
                    status="Active",
                    is_test_account=True,
                ),
                EmployeeRecord(
                    employee_id="GLX-003",
                    name="Candidate Two",
                    email=get_candidate2_email(),
                    department="Engineering",
                    role="Engineering Manager",
                    status="Active",
                    is_test_account=True,
                ),
            ]

        return [
            EmployeeRecord(
                employee_id="EMP-001",
                name="Ubaid Qureshi",
                email=get_owner_email(),
                department="Executive",
                role="Owner & Managing Director",
                status="Active",
                is_test_account=True,
            ),
            EmployeeRecord(
                employee_id="EMP-002",
                name="Sarah Jenkins",
                email=get_recruiter_email(),
                department="HR",
                role="Recruitment Lead",
                status="Active",
                is_test_account=True,
            ),
            EmployeeRecord(
                employee_id="EMP-003",
                name="Tariq Mahmood",
                email=get_hm_email(),
                department="Engineering",
                role="Hiring Manager / Tech Lead",
                status="Active",
                is_test_account=True,
            ),
            EmployeeRecord(
                employee_id="EMP-004",
                name="Zainab Ali",
                email=get_employee_email(),
                department="Engineering",
                role="Staff Software Engineer",
                status="Active",
                is_test_account=True,
            ),
            EmployeeRecord(
                employee_id="EMP-005",
                name="Hamza Khan",
                email="hamza.khan@acmetech.internal",
                department="Sales",
                role="Sales Executive",
                status="Active",
                is_test_account=False,
            ),
            EmployeeRecord(
                employee_id="EMP-006",
                name="Ayesha Siddiqua",
                email="ayesha.s@acmetech.internal",
                department="Operations",
                role="Operations Specialist",
                status="Active",
                is_test_account=False,
            ),
        ]
