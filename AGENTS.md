# Tourvaa backend

## Local verification

Work from this directory. The Next.js client lives in the sibling `tourvaa-admin-frontend` repository. Preserve unrelated edits in both repositories.

Use the project virtual environment and `requirements-dev.txt`. In a dedicated PowerShell session, run the isolated unit suite with a fresh temporary directory.

```powershell
$env:DATABASE_URL = 'sqlite:///:memory:'
$files = Get-ChildItem tests -Filter 'test_*_unit.py' | Select-Object -ExpandProperty FullName
.\venv\Scripts\python.exe -m pytest -q $files --basetemp="$env:TEMP\tourvaa-$([guid]::NewGuid())"
.\venv\Scripts\python.exe -m pip check
```

Other test modules can call a running API. Use a dedicated test service and synthetic accounts for integration tests. Keep any write tests isolated from real payments, email and production data.

## Security and finance

- Never include credentials, tokens, private documents or personal data in logs, fixtures or reports. Use the example environment files for configuration names.
- Keep private documents outside public storage. Verify ownership and role permissions on each download, report, export and status update. Test rejected requests as well as successful ones.
- Preserve separate Admin and normal signing domains, token expiry, session revocation, CSRF checks and provider-specific signature verification. Check existing token compatibility when updating authentication libraries.
- Check dependency updates with `pip check` and a vulnerability audit of the installed environment. Record any outstanding advisories and limitations.
- An Agent reservation can name a Customer as a traveller. Only the payer owes the balance. Use the stored financial snapshot for Supplier amounts. Keep audited manual statuses separate from settlement and approvals.
- Apply the approved Agent or Affiliate ID percentage to the complete discounted storefront total, including fees and add-ons. Use net payments for earnings and the full total for an unpaid Reserve Now estimate. Tourvaa absorbs any shortfall. Keep fixed agreements and settled payouts intact. Preserve approved pricing, refund and webhook handling unless explicitly in scope. Keep migrations, historical changes and deployment separate from local verification.
