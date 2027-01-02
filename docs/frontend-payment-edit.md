# Frontend guide: payment corrections

A payment is never edited directly. Staff ask for a correction, and a different
person with the approve right decides it. The payment, its receipts and the
enrollment's balance do not change until the request is approved.

## Who can do what

| Right | What it allows |
|---|---|
| `lead.change_payment` | Ask for a correction. Also confirm, void, move to another account and make a new receipt. |
| `lead.approve_paymentchangerequest` | See the correction inbox and approve or reject requests for other people. |
| Both | Ask, and decide requests that other people made. |
| The super admin | Every right, but still cannot approve or reject their own request. |

- The requester can withdraw a waiting request.
- One request waits per payment. Only pending and successful payments can get one.
- A request becomes **Outdated** when its payment moves, is voided or is deleted
  before it is approved. It is also Outdated if the amount no longer fits at
  approval time.
- Roles that already record payments keep `lead.change_payment`. The new approve
  right is offered on the Roles screen under **Money**. The default Accountant
  and Branch Manager roles get it on deploy.

## 1. Ask for a correction

`POST /api/leads/{lead}/enrollments/{enrollment}/payments/{payment}/request-change/`

Send only the fields that change, plus `reason`:

| Field | Type | Notes |
|---|---|---|
| `amount` | money string, > 0 | Checked against what can still be paid, counting this payment's own amount as paid back. |
| `payment_date` | ISO datetime | |
| `account` | payment account id | Must be an active account. |
| `transaction_reference` | text or `null`/`""` | `""`/`null` clears it. |
| `notes` | text or `null`/`""` | `""`/`null` clears it. |
| `reason` | text, **required** | Shown to the approver and in the enrollment history. |

```json
{ "amount": "6000", "transaction_reference": "TX-1", "reason": "Typed 5000, the student paid 6000" }
```

The reply is `202` because the request always waits for a different approver:

```json
{
  "applied": false,
  "change": { "status": "pending", "summary": ["Amount: NPR 5,000 → NPR 6,000"] },
  "payment": { "pending_change": { "id": 12, "summary": ["Amount: NPR 5,000 → NPR 6,000"] } }
}
```

The older `.../edit/` path accepts the same body and creates the same request.
`PATCH` and `PUT` on a payment are refused.

Common `400` errors: "Nothing changed. Change a value first.", "Amount must be
more than 0.", the amount check, "A correction for this payment is already
waiting.", and "A voided payment can't be corrected". A Fonepay payment keeps its
amount and account; date, reference and note can still be corrected.

After `202`, refresh the enrollment, its payments and the inbox. The payment row
shows **Correction waiting** until it is decided.

## 2. The inbox

`GET /api/payment-changes/` is newest first, paged, and needs
`lead.approve_paymentchangerequest`. Filters: `status`
(`pending`, `approved`, `rejected`, `cancelled`, `outdated`), `lead`,
`enrollment`, `payment`, and `mine=true`.

Each row has `summary` lines (show those, don't rebuild the text), `reason`,
`requested_by_name`, `created_at`, `status`, `status_display`, `can_decide`,
`can_cancel`, and `reject_reason`. `can_decide` is false for the requester.

| Action | Endpoint | Who |
|---|---|---|
| Approve | `POST /api/payment-changes/{id}/approve/` | Approver, not the requester |
| Reject | `POST /api/payment-changes/{id}/reject/` with `{"reason": "..."}` | Approver, not the requester |
| Withdraw | `POST /api/payment-changes/{id}/withdraw/` (or `/cancel/`) | The requester |

Approve starts a spinner and can't be pressed twice. Reject asks for a reason.
Deciding a request refreshes the request list, the enrollment, the payments and
the invoices.

## 3. What approval does

- Applies the change in one transaction with the request and the payment locked.
- Rechecks that the payment still matches the snapshot taken at `ask` time.
- Raises the enrollment history row `correct_payment`, "Payment corrected", with
  the before and after values, the reason, the requester and the approver.
- If the amount or date changed, cancels the old receipt and issues a new one. A
  reference or note change keeps the receipt.
- If the payment moved, was voided or deleted, or the amount no longer fits, the
  request becomes **Outdated**. The approval answers `400` with a clear `detail`.
  An already Outdated request is refused the same way.
- The requester and approvers get notifications. Requesters see their own
  rejected request and its reason on the payment row.

## 4. Screens

- **Payment corrections** page (`/payment-corrections`) is the approver's inbox.
  It has Waiting, Approved, Rejected and Outdated tabs; approve, reject and
  withdraw controls; and empty, loading and error states. The sidebar item shows
  the number of waiting requests. Opening the URL without the approve right
  shows a clear "No access" screen.
- **Payments** and the lead's **Payments** tab show a `Correction waiting`,
  `Correction rejected` or `Corrected` marker on the row. Requesters can see
  their rejected reason. Approvers can open the payment's correction history.
- The **Request correction** dialog is prefilled with the payment's amount,
  date, account, reference and note. It sends only changed values and requires a
  reason. If nothing changed, the form says so and the server refuses the save.
- The **Record payment** dialog counts pending payments: the amount hint says
  how much can be taken now and how much is pending. When pending payments cover
  everything left, the amount input is disabled and the message names the
  pending amount.

## 5. Tests and checks

Backend:

```bash
python manage.py test apps.lead.test_payment_edits
python manage.py test apps.lead.test_flow_money.PendingTotalTests
python manage.py test apps.account.tests apps.global_config.tests.ReadRuleTests
python manage.py test apps
```

Frontend:

```bash
npm run build
npm run lint
```
