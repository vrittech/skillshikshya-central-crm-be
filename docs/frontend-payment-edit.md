# Frontend guide: changing a payment takes two people

Replaces the first version of this guide (requirement 20), where someone with `lead.change_payment` edited a payment at once. **That no longer happens for anyone, the super admin included.**

The full API (bodies, replies, errors) is in the [payments API guide](../apps/app_documents/lead_app_enrollments_payments_api_guide.md#payment-corrections). This page says what the screens have to change.

## 1. Who does what

| Who | What they can do |
|---|---|
| `lead.change_payment` ("Payment: Edit") | **Ask** for a correction of the amount, date, account, reference or note, with a reason. Withdraw their own while it waits. |
| `lead.approve_paymentchangerequest` ("Payment corrections: Approve or reject") | See the inbox, approve or reject. **Never their own.** |
| The super admin | Both, but not their own either. |
| Only `lead.add_paymentchange` | Nothing any more. The Roles screen lists the right as not used. |

## 2. What breaks in the current screens until they change

The old calls still answer, so nothing crashes, but these screens are wrong:

| Screen | Now | Change to |
|---|---|---|
| Edit dialog (`payment-edit.tsx`): "Save changes" and the new-receipt warning for people with the edit right | `edit/` always answers 202 with `applied: false`. The toast already says "Sent for approval". | Always "Ask for a correction" / "Send for approval". |
| Change account (`payment-actions.tsx`) | `account/` answers 202 and the payment is **not** moved. | Say "Sent for approval" instead of moved. |
| Payments › "Edits to approve" and "My edit requests" (`/payment-changes/`) | New requests are **not** here, only old edits. Without §3 nobody can approve new ones from the app. | Read `/payment-corrections/`. |
| "Edit waiting" badge (`pending_change`) | Stays `null` for new requests. | Use `waiting_correction`. |
| Edit button shown for `lead.add_paymentchange` | The server answers 403. | Show it for `lead.change_payment` only. |

## 3. Calls

| Action | Call |
|---|---|
| Ask | `POST /api/leads/{lead}/enrollments/{enrollment}/payments/{payment}/request-correction/`: only the fields that change, and `reason`. 201 with the correction. |
| Inbox | `GET /api/payment-corrections/?status=waiting` |
| Approve | `POST /api/payment-corrections/{id}/approve/` |
| Reject | `POST /api/payment-corrections/{id}/reject/` `{ "reason": "…" }` (**required** now) |
| Withdraw | `POST /api/payment-corrections/{id}/withdraw/` |

- Show the buttons from `can_decide` and `can_withdraw`, not from the rights.
- On a payment, `waiting_correction` is `null` or `{ id, summary, reason, requested_by, requested_by_name, created_at }`. Hide "Ask for a correction" while it is set.
- There is no list of one's own requests for someone without the approve right: use `waiting_correction`, and `rejected_correction` (`{ id, summary, reason, reject_reason, decided_by_name, decided_at }` or `null`), which only the person who asked gets.
- After an approval, refresh the enrollment, its payments, receipts and history. A new amount or date makes a new receipt; another account, reference or note keeps it.
- A correction can come back `outdated`: the payment was changed, voided or deleted first. Offer to ask again.
- Enrollment history has a new action, `correct_payment` ("Payment corrected"). It is a money row.

## 4. The most a payment can be

Enrollments carry `pending_total`. For a new payment the most is `remaining_amount - pending_total`. For a correction, add the payment's own amount back (pending or successful).
