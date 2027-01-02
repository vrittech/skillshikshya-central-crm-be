# Frontend guide: payment correction requests (US-1..US-5)

A payment's **amount, date, account, reference and note** can be corrected through a correction request.

## How the flow works

| Who | What happens |
| --- | --- |
| User with **`lead.change_payment`** ("Payment: Edit/Request correction") | Submits a correction request. The request is created as **pending** (waiting for approval). |
| User with **`lead.approve_paymentchangerequest`** ("Payment corrections: Approve") | Reviews requests in the corrections inbox and **approves** or **rejects** them. |

Rules:
- The requester **cannot approve/reject their own request** (including super admin).
- Only one waiting correction request per payment.
- Only pending/successful payments can be corrected.
- At least one value must change; reason is required.
- Amount is revalidated at request time and again at approval time.
- If the payment changed since the request was made (snapshot mismatch), or was voided/deleted, the request becomes **Outdated**.

## 1. Create a correction request

`POST /api/leads/{lead}/enrollments/{enrollment}/payments/{payment}/edit/`

Body (only fields to change + reason):

```json
{
  "amount": "6000.00",
  "payment_date": "2026-04-06T10:15:00+05:45",
  "account": 3,
  "transaction_reference": "TXN-99",
  "notes": "Correct ref",
  "reason": "Typed 5000, paid 6000"
}
```

Response `202` (pending request created):

```json
{
  "applied": false,
  "change": { "id": 17, "status": "pending", "status_display": "Waiting for approval", "summary": ["Amount: NPR 5,000 -> NPR 6,000"], "...": "..." },
  "payment": { "id": 55, "pending_change": { "id": 17, "summary": ["..."], "reason": "...", "requested_by_name": "Sita" }, "latest_correction": null, "rejected_correction": null, "...": "..." }
}
```

## 2. Approve / reject / cancel

List inbox:
`GET /api/payment-changes/?status=pending` (also `approved`, `rejected`, `outdated`, `mine=true`, `payment=`, `enrollment=`, `lead=`)

```json
{ "count": 1, "next": null, "previous": null, "results": [ { "id": 17, "status": "pending", "lead_name": "Ramesh", "requested_by_name": "Sita", "summary": ["Amount: NPR 5,000 -> NPR 6,000"], "reason": "...", "can_decide": true, "can_cancel": false } ] }
```

- Approve: `POST /api/payment-changes/{id}/approve/` -> `200` (applied). Requires `lead.approve_paymentchangerequest`; cannot approve own request.
- Reject: `POST /api/payment-changes/{id}/reject/` body `{ "reason": "..." }` -> `200`. Requires `lead.approve_paymentchangerequest`; cannot reject own request.
- Cancel: `POST /api/payment-changes/{id}/cancel/` -> `200` (requester only, while pending).

## 3. What happens when approved

- Payment is updated and enrollment history gets a **"Payment corrected"** row (`action: "edit_payment"`) with before/after values and both people.
- All in one transaction; on failure nothing changes.
- If **amount or date** changed on a successful payment: old receipt is cancelled and a new one is issued (new number). Reference/notes-only corrections keep the existing receipt.
- If the payment no longer matches the request snapshot, approval fails and the request becomes **Outdated**.

## 4. Payment payload fields

Payment objects (enrollment payment list and `GET /api/payments/`) include:

| Field | Meaning |
| --- | --- |
| `pending_change` | Waiting correction request summary (or `null`). |
| `latest_correction` | Latest approved correction (who asked, who approved, reason, summary, decided_at) or `null`. |
| `rejected_correction` | Latest rejected correction requested by current user (includes `reject_reason`) or `null`. |
| `edit_count` | Number of applied corrections. |

## 5. UI behavior (implemented)

- Payment row action: **Request correction** (for users with `lead.change_payment`).
- Waiting badge: **Correction waiting**.
- Approved marker: **Corrected** (tooltip shows asked by / approved by / reason / summary; history dialog shows full record).
- Rejected marker: **Correction rejected** (shows rejection reason to requester).
- Corrections inbox page: `/payment-corrections` with Waiting/Approved/Rejected/Outdated tabs, approve/reject actions, and waiting-count menu badge.

## 6. Permissions

- Request correction: `lead.change_payment`
- Approve/reject correction inbox items: `lead.approve_paymentchangerequest`
