# KRA eTIMS receipts (via Bizkit)

Only sales the cashier marks **KRA receipt** get a KRA tax invoice. Returns and voids of
those sales automatically get a credit note. Invoices and credit notes share one gap-free
number sequence and are sent to Bizkit strictly in number order.

## Environment variables (Vercel project `pos`, never in the database)

| Variable | Example | Notes |
|---|---|---|
| `BIZKIT_BASE_URL` | `https://etims-sandbox.biznesskit.co.ke/v1` | confirm with Bizkit |
| `BIZKIT_TOKEN` | `…` | Bearer token from Bizkit |
| `KRA_PIN` | `P051234567Q` | business PIN (also the `Kra-Pin` header) |
| `KRA_BUSINESS_NAME` | `MWAMBA LIQUOR` | printed on receipts |
| `KRA_BRANCH_CODE` | `00` | head office is `00` |
| `BIZKIT_WEBHOOK_SECRET` | long random string | part of the webhook URL |
| `CRON_SECRET` | long random string | protects the resend endpoint |
| `KRA_DEFAULT_ITEM_CLASS` | from `/select-item-classification-list` | used when a product has none |
| `KRA_TAX_CODE_MAP` | `B:A` | only if Bizkit's tax letters differ from standard eTIMS (A exempt, B 16%, C zero, D non-VAT, E 8%) |
| `KRA_SALES_TYPE_CODE`, `KRA_RECEIPT_TYPE_INVOICE`, `KRA_RECEIPT_TYPE_CREDIT`, `KRA_SALE_STATUS_CODE`, `KRA_CREDIT_NOTE_REASON_CODE`, `KRA_PACKAGING_UNIT_CODE`, `KRA_QUANTITY_UNIT_CODE`, `KRA_ITEM_TYPE_CODE` | | defaults follow standard eTIMS codes; confirm in the sandbox |

Without `BIZKIT_BASE_URL` + `BIZKIT_TOKEN` + `KRA_PIN`, KRA documents are still created and
numbered but stay **pending** until Bizkit is connected; then they are sent in order.

## Endpoints

- `POST /api/sales/` with `kra_receipt: true`, optional `kra_customer_name`, `kra_customer_pin`
- `POST /api/sales/<id>/kra_invoice/` issue for an earlier sale (same day only)
- `GET /api/kra/config/` business details for receipts + `enabled`
- `GET /api/kra/invoices/?status=` list (manager/admin); `POST /api/kra/invoices/<id>/retry/`
- Webhook to register with Bizkit (`/set-esb-client-webhooks-endpoint`, invoices URL):
  `https://pos-iota-five.vercel.app/api/kra/webhooks/<BIZKIT_WEBHOOK_SECRET>/`
- `GET|POST /api/kra/cron/transmit/` with `Authorization: Bearer <CRON_SECRET>` resends waiting documents

## Still to confirm with Bizkit (sandbox)

Base URL, token, device serial (branch initialization), the tax-type letter for 16% VAT,
an item classification code for alcoholic drinks, the receipt/sales type codes, and whether
their webhook payload uses the field names in their PDF (`etims_receipt_signature`, …).
