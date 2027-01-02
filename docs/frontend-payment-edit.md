# Frontend guide: editing a payment, by approval (requirement 20)

Backend branch: `feat/requirements-unblocked`.

## 0. In one minute

A payment's **amount, date, account, reference and note** can be edited, with a reason. Every edit waits until **a different person** approves it.

| Who | What happens |
|---|---|
| Has **`lead.change_payment`** ("Payment: Edit") or **`lead.add_paymentchange`** ("Payment corrections: Ask for a correction") | They **ask** for the edit. It always waits. |
| Has **`lead.approve_paymentchangerequest`** ("Payment corrections: Approve or reject") | They see every waiting edit, and approve or reject the ones **others** asked for. |
| The person who asked | They can cancel it, never approve or reject it, **not even the super admin**. |
| No right to ask | No Edit button. The server answers 403. |

- Every edit, applied or asked, is kept as a **payment change** record, so a payment's edits can be listed.
- **One edit at a time:** while an edit of a payment waits, nobody can edit that payment until it's approved, rejected or cancelled.
- If the payment is changed, voided or deleted while the edit waits, the edit becomes **outdated** and can't be applied. Ask again.
- On deploy, every role that has "record payments" (`lead.add_payment`) also gets "ask for an edit", and every role with `lead.change_payment` also gets `lead.approve_paymentchangerequest`.

---

## 1. Edit a payment

`POST /api/leads/{lead}/enrollments/{enrollment}/payments/{payment}/edit/`

Send **only the fields that change**, plus `reason`:

| Field | Type | Notes |
|---|---|---|
| `amount` | money string, > 0 | |
| `payment_date` | ISO datetime | |
| `account` | payment account id | Must be an account in use (active). |
| `transaction_reference` | text or `null`/`""` | `""`/`null` clears it. |
| `notes` | text or `null`/`""` | `""`/`null` clears it. |
| `reason` | text, **required** | Why. Shown in the enrollment history and to the approver. |

```json
{ "amount": "6000", "transaction_reference": "TX-1", "reason": "Typed 5000, the student paid 6000" }
```

### Reply

Always **202**: it waits for approval.

```json
{
  "change": { ...a payment change, see §3... , "status": "pending" },
  "payment": { ...the payment, as in the payments list... }
}
```

Refresh the payments list (the row now shows "Correction waiting", §2). After an **approval** (§3), refresh the enrollment, its payments, its invoices/receipts and its history: the balance, receipt and history changed.

### What the server does when an edit is applied

1. Saves the new values.
2. Adds a **"Payment corrected"** row to the enrollment history (`action: "edit_payment"`). Its reason reads like `Amount: NPR 5,000 → NPR 6,000; Reference: – → TX-1. Typed 5000, … Asked by Sita.` `before` and `after` hold the old and new values.
3. If the payment is **successful** and its amount, date or account changed: it **cancels the old receipt and makes a new one** (new number), emailed to the student like "New receipt". Changing only the reference or note keeps the receipt.
4. Paid, left to pay and batch money follow automatically.

### Errors (400 unless noted)

| Where | Message | When |
|---|---|---|
| `amount` | "Amount must be more than 0." | |
| `amount` | "This is more than what is left to pay (NPR 25,000). Check the amount." | The new amount is over what can be paid on this enrollment, counting this payment's own old amount and other payments waiting. |
| `amount` | "The refunds (NPR …) would be more than what was paid. Check the amount." | Lowering a payment below what was refunded. |
| `account` | "Pick an account in use." | Inactive account. |
| `reason` | "Say why the payment needs correcting." | |
| `detail` / non-field | "Nothing changed. Change a value first." | All sent values equal the current ones. |
| non-field | "A correction of this payment is already waiting. It has to be decided or withdrawn first." | |
| non-field | "A voided payment can’t be corrected." (or failed/refunded) | Only pending and successful payments can be edited. |
| non-field | "This payment was made online (Fonepay): its amount and account can’t change." | Date, reference and note still can. |
| 403 | "You can’t ask for a payment correction." | No right to ask. |

Non-field errors come as a list (`["…"]`) or `{"non_field_errors": ["…"]}`; show them at the top of the dialog.

---

## 2. Payment fields that are new

Both the enrollment's payments (`…/enrollments/{id}/payments/`) and the global payments list (`/api/payments/`) now carry:

| Field | Meaning |
|---|---|
| `pending_change` | `null`, or the edit waiting on this payment: `{ id, after, summary: ["Amount: NPR 5,000 → NPR 7,000"], reason, requested_by, requested_by_name, decided_by_name, reject_reason, created_at }` |
| `edit_count` | How many edits were applied to it. Show "Corrected" (with the count) when > 0; click → its edits (§3 with `?payment=`). |
| `latest_correction` | `null`, or the last edit applied to it, shaped like `pending_change`. Show it when hovering "Corrected". |
| `my_rejected_change` | `null`, or the signed-in user's own last edit of this payment if it was rejected, with its `reject_reason`. Nobody else gets it, and asking again clears it. |

---

## 3. Payment changes (the list and the decisions)

`GET /api/payment-changes/` (needs `lead.view_payment` or `lead.approve_paymentchangerequest`), newest first, paged. People with the approve right see every edit in the workspace; others see the ones they asked for and the approved ones. An edit from another workspace is a 404. Filters:

| Query | |
|---|---|
| `status` | `pending`, `approved`, `rejected`, `cancelled`, `outdated` |
| `lead`, `enrollment`, `payment` | ids |
| `mine=true` | Only the edits I asked for. |

Each row:

```json
{
  "id": 12, "payment": 40, "enrollment": 9, "lead": 31, "lead_name": "Sita Rai", "course_name": "Python",
  "payment_amount": "5000.00", "payment_status": "successful",
  "before": { "amount": "5000.00", "payment_date": "…", "account": null, "account_name": "Cash", "transaction_reference": null, "notes": null },
  "after": { "amount": "7000.00" },
  "summary": ["Amount: NPR 5,000 → NPR 7,000"],
  "reason": "Wrong amount", "status": "pending", "status_display": "Waiting for approval",
  "requested_by": 4, "requested_by_name": "Sita", "decided_by": null, "decided_by_name": null,
  "decided_at": null, "reject_reason": "", "created_at": "…",
  "can_decide": true, "can_cancel": false
}
```

- `before` holds all the payment's values when it was asked. `after` holds only the fields that change, with `account_name` for an account change.
- `payment`, `payment_amount` and `payment_status` are `null` once the payment was deleted.
- Show `summary` lines rather than building text yourself.
- `can_decide`: show **Approve / Reject** (it is pending, someone else asked for it, and the user has the approve right).
- `can_cancel`: show **Cancel** (the user asked for it and it is pending).

| Action | Call | Who | Reply |
|---|---|---|---|
| Approve | `POST /api/payment-changes/{id}/approve/` | `lead.approve_paymentchangerequest`, not the person who asked | the change, `status: "approved"`. Applied exactly as in §1. |
| Reject | `POST /api/payment-changes/{id}/reject/` `{ "reason": "…" }` (reason required) | `lead.approve_paymentchangerequest`, not the person who asked | the change, `status: "rejected"` |
| Cancel | `POST /api/payment-changes/{id}/cancel/` | the person who asked | the change, `status: "cancelled"` |

Errors:
- 403: "You can’t approve or reject your own edit. Someone else has to." / "Only the person who asked can cancel this edit."
- 400: "This edit was already approved." (or rejected/cancelled/outdated).
- 400 on approve: "The payment changed since this was asked, so this correction is outdated. Ask again." Its status is now `outdated`, so refresh the list.
- 400 on approve: any §1 rule that no longer holds, for example the amount is now more than what is left.

---

## 4. Notifications (bell)

- When an edit is **asked for**, everyone who can approve it gets a notification "**Payment correction to approve**": active users with `lead.approve_paymentchangerequest`, plus the super admin, who can open that workspace, without the person who asked. Its message has the person, the student, the summary and the reason.
- When it is **approved or rejected**, the person who asked gets "**Payment correction approved**" / "**Payment correction rejected**" (with the reject reason).
- Link: `/leads/{lead}?enrollment={enrollment}`. Open the lead on that enrollment's payments.

---

## 5. UI

### 5.1 Payment row menu (`pages/leads/components/payment-actions.tsx`, and the global Payments page)

- **"Request correction"**:
  - shown when `hasPerm("lead.change_payment") || hasPerm("lead.add_paymentchange")`;
  - the payment is `pending` or `successful`;
  - `pending_change` is `null`.
- The dialog's title and button read the same.
- When `pending_change` is set: show a **"Correction waiting"** badge on the row, with a tooltip of its `summary` and who asked. Hide Request correction.
  - With `lead.approve_paymentchangerequest`, when someone else asked: show **Approve / Reject** right there.
  - For the person who asked: show **Withdraw my request**, never Approve / Reject.

### 5.2 Request correction dialog

- Prefill amount, date, account (active accounts only), reference and note from the payment. **Reason is required.**
- Send only the fields the user changed. If nothing changed, say so on the form.
- For a Fonepay payment (`payment_method === "fonepay"`), lock Amount and Account.
- Hint under Amount: "At most NPR {max}" if you show it. The server checks anyway.
- Warn when amount/date/account change on a successful payment: "Once approved, the receipt is cancelled and a new one sent to the student."
- After **202**: toast "Correction sent for approval", and refresh the payments.

### 5.3 Approvals list

- A **"Payment corrections"** page (`/payment-corrections`) with tabs Waiting, Approved, Rejected and Outdated:
  - `GET /api/payment-changes/?status=pending` (or `approved`, `rejected`, `outdated`);
  - the page and its menu item only for `hasPerm("lead.approve_paymentchangerequest")`.
  - Columns: student, course, summary, reason, asked by, when, Approve / Reject.
  - Show the waiting count on the menu item.
- **"My correction requests"** on the **Payments** page: `?mine=true` for people with the ask right, showing the status and the reject reason.
- On a payment's detail: its edits, from `?payment={id}`, all statuses.

### 5.4 Enrollment history

A new action `edit_payment`, "Payment corrected". It is a money row, so it's shown only to users with `lead.view_payment`. Show its reason; `before`/`after` can be shown as a small diff.

### 5.5 Roles screen

The rights come from the server (`GET /api/permissions/grouped/`), so nothing to hard-code. In **Money** there is a new group "**Payment corrections**" with "**Ask for a correction**" and "**Approve or reject**".

---

## 6. Checklist

- [ ] Types: `ApiPayment.pending_change`, `ApiPayment.edit_count`; new `ApiPaymentChange`.
- [ ] Service: `editPayment(lead, enrollment, payment, body)`; `listPaymentChanges(params)`; `approve/reject/cancelPaymentChange(id)`.
- [ ] Payment row: Request correction, "Correction waiting" badge, Approve / Reject / Withdraw.
- [ ] Request correction dialog with the rules in §5.2.
- [ ] "Payment corrections" page (+ count on the menu item); Payments page: "My correction requests".
- [ ] Enrollment history label for `edit_payment`.
- [ ] Notifications open the lead on the enrollment.
