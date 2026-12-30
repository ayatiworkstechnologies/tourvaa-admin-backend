# Tourvaa backend

## Task scope

- Fix only the requested bugs or listed corrections. Treat screenshots and documents as evidence within that scope. For a review or question, report findings without editing unless asked.
- Trace the cause and make the smallest complete fix. Touch another module or repository only when the fix requires it. Preserve unrelated behavior and edits. Skip incidental cleanup, refactors, upgrades and formatting.
- Reuse known context. Search by exact error, route or symbol and read only relevant sections. Limit logs to the failure and nearby lines. Avoid repeated reads and runs unless something changed.
- Stop when the requested behavior is verified. Briefly report the fix, targeted checks and any remaining blocker. Flag unrelated serious risks separately without expanding the task.

## Local verification

Work from this directory. The Next.js client lives in the sibling `tourvaa-admin-frontend` repository. Preserve unrelated edits in both repositories.

Use the project virtual environment and `requirements-dev.txt`. Select tests for the changed behavior and its callers. In a dedicated PowerShell session, target one unit file or append `::test_name` for a single case. This example covers booking financials.

```powershell
$env:DATABASE_URL = 'sqlite:///:memory:'
.\venv\Scripts\python.exe -m pytest -q tests/test_booking_financials_unit.py --tb=short -o "cache_dir=$env:TEMP\tourvaa-cache-$([guid]::NewGuid())" --basetemp="$env:TEMP\tourvaa-$([guid]::NewGuid())"
```

Other test modules can call a running API. Use a dedicated test service and synthetic accounts for integration tests. Keep any write tests isolated from real payments, email and production data.

## Focused testing and CI/CD

- Run only checks for the changed behavior and affected callers. For documentation, check the diff and changed commands or paths. Leave full suites, builds and scans to CI unless requested or required to reproduce a failure.
- For schema changes test the migration, upgrade to head and run `alembic check` on disposable MySQL.
- For CI/CD issues inspect the affected commit and first failing step in `.github/workflows/ci-cd.yml`. Reproduce that step first. Preserve all gates and distinguish local results from GitHub and deployment status.

## Security and finance

- Never include credentials, tokens, private documents or personal data in logs, fixtures or reports. Use the example environment files for configuration names.
- Keep private documents outside public storage. Verify ownership and role permissions on each download, report, export and status update. Test rejected requests as well as successful ones.
- Preserve separate Admin and normal signing domains, token expiry, session revocation, CSRF checks and provider-specific signature verification. Check existing token compatibility when updating authentication libraries.
- Check dependency updates with `pip check` and a vulnerability audit of the installed environment. Record any outstanding advisories and limitations.
- An Agent reservation can name a Customer as a traveller. Only the payer owes the balance. Use the stored financial snapshot for Supplier amounts. Keep audited manual statuses separate from settlement and approvals.
- Apply the approved Agent or Affiliate ID percentage to the complete discounted storefront total, including fees and add-ons. Use net payments for earnings and the full total for an unpaid Reserve Now estimate. Tourvaa absorbs any shortfall. Keep fixed agreements and settled payouts intact. Preserve approved pricing, refund and webhook handling unless explicitly in scope. Keep migrations, historical changes and deployment separate from local verification.
