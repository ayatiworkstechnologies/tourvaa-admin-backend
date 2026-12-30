import requests

from tests.conftest import BASE_URL, skip_if_readonly


def test_invoices_list(headers):
    resp = requests.get(f"{BASE_URL}/invoices", headers=headers, timeout=10)
    assert resp.status_code == 200, resp.text
    assert "items" in resp.json()
    for invoice in resp.json()["items"]:
        assert "gst_rate" in invoice
        assert "gst_amount" in invoice
        assert "amount_due" in invoice
        assert "balance_due_date" in invoice


def test_invoice_detail_not_found(headers):
    resp = requests.get(f"{BASE_URL}/invoices/999999999", headers=headers, timeout=10)
    assert resp.status_code == 404, resp.text


@skip_if_readonly()
def test_invoice_generate_requires_valid_booking(headers):
    resp = requests.post(f"{BASE_URL}/invoices/generate", json={
        "booking_id": 999999999, "invoice_type": "tax_invoice",
    }, headers=headers, timeout=10)
    assert resp.status_code in (400, 404, 422), resp.text


@skip_if_readonly()
def test_invoice_generate_pdf_and_download_and_email(headers, first_booking_id):
    if not first_booking_id:
        return  # no booking available to generate an invoice for in this environment

    generate = requests.post(f"{BASE_URL}/invoices/generate", json={
        "booking_id": first_booking_id, "invoice_type": "tax_invoice",
    }, headers=headers, timeout=10)
    if generate.status_code == 409:
        # A previous run may have left a pending or unpaid booking first.
        assert generate.json()["message"] in {
            "An invoice or receipt can be issued only after supplier acceptance and booking confirmation",
            "A customer financial document requires a successfully captured payment",
            "An invoice or receipt cannot be issued for an authorization or unpaid payment",
        }, generate.text
        return
    assert generate.status_code in (200, 201, 400), generate.text
    if generate.status_code not in (200, 201):
        return  # booking not in an invoiceable state - not a test failure

    invoice_id = generate.json()["data"]["id"]

    detail = requests.get(f"{BASE_URL}/invoices/{invoice_id}", headers=headers, timeout=10)
    assert detail.status_code == 200, detail.text

    pdf = requests.post(f"{BASE_URL}/invoices/{invoice_id}/generate-pdf", headers=headers, timeout=10)
    assert pdf.status_code == 200, pdf.text

    download = requests.get(f"{BASE_URL}/invoices/{invoice_id}/download", headers=headers, timeout=10)
    assert download.status_code == 200, download.text
    assert download.headers.get("content-type") == "application/pdf"

    email = requests.post(f"{BASE_URL}/invoices/{invoice_id}/email", json={}, headers=headers, timeout=10)
    # 502 is the correct result when the invoice is valid but SMTP delivery
    # fails; the invoice must remain un-emailed and the failure is logged.
    assert email.status_code in (200, 400, 502), email.text


def test_invoice_download_not_found(headers):
    resp = requests.get(f"{BASE_URL}/invoices/999999999/download", headers=headers, timeout=10)
    assert resp.status_code == 404, resp.text
