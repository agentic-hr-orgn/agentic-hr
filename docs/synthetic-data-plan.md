# Synthetic Data Kit - No Real Data Till Pilot

1 Company: Acme Tech Solutions
40 Employees: 4 depts - HR (5), Eng (15), Sales (10), Ops (10)
10 CVs: 5 scanned PDF (for Docling OCR test), 5 text PDF
6 Policy Docs: Leave Policy (Eng+Urdu), Attendance, Code of Conduct
3 Months Attendance: Jan-Mar 2024 sample

# Test Accounts - 6 Synthetic Slots (Workspace Workaround)

Default synthetic identities use RFC 2606 `.example` domains (optionally overridden locally via `SEED_*_EMAIL` in `.env` for live OAuth testing; never committed):

1. owner - `owner@acme-tech.example` (`SEED_OWNER_EMAIL`)
2. recruiter - `recruiter@acme-tech.example` (`SEED_RECRUITER_EMAIL`)
3. hm - `hm@acme-tech.example` (`SEED_HM_EMAIL`)
4. employee - `employee@acme-tech.example` (`SEED_EMPLOYEE_EMAIL`)
5. candidate1 - `candidate1@globex-corp.example` (`SEED_CANDIDATE1_EMAIL`)
6. candidate2 - `candidate2@acme-tech.example` (`SEED_CANDIDATE2_EMAIL`)

All 6 are test users for gmail.send, drive.file, spreadsheets, calendar.events

spreadsheets google sheet : https://docs.google.com/spreadsheets/d/1pCUc-PbDnRpYs8MBCRTM6twq2MHjwpp9vSUxKAdCKOU/edit?usp=sharing
