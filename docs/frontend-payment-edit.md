# Frontend guide: payment corrections

A payment's **amount, date, account, reference and notes** can be corrected, with a reason, and only with **two people**: one asks, another approves. This replaces the earlier flow, where `lead.change_payment` edited a payment at once.

Endpoints, payloads and errors are in [the payments API guide](../apps/app_documents/lead_app_enrollments_payments_api_guide.md#correcting-a-payment).

## What changed for the frontend

| Before | Now |
|---|---|
| `POST …/payments/{id}/edit/` (200 applied, 202 waiting) | `POST …/payments/{id}/request-change/` (201, always waiting) |
| `lead.change_payment` edits at once and approves | `lead.change_payment` asks |
| `lead.add_paymentchange` asks | No longer used. Taken off every role by migration `lead 0093`. |
| | `lead.approve_paymentchangerequest` sees the inbox, approves and rejects |
| Payment field `edit_count` | `last_correction` and `my_rejected_change` |
| `GET /api/payment-changes/` with `lead.view_payment` | With `lead.approve_paymentchangerequest`, or `?mine=true` with `lead.change_payment` |
| Reject reason optional | Required |
| Statuses `pending`, `approved`, `rejected`, `cancelled` | Also `outdated` |
| History action `edit_payment` | `correct_payment`. Old `edit_payment` rows stay. |

**After deploying:** no role holds `lead.approve_paymentchangerequest` yet, so only the super admin can approve. Give it to a role on the Roles screen (Money, Payment corrections).

## Where it shows

- **Payment row:** "Request correction" in the menu, and "Withdraw my request" for the person who asked. Badges: "Correction waiting", "Correction rejected" (only to the person who asked) and "Corrected".
- **Payment corrections page** (`/payment-corrections`): Waiting, Approved, Rejected and Outdated, with the waiting count on its menu item.
- **Payments page:** "My correction requests".
- **Bell:** approvers hear of a new request, and the person who asked hears of the decision.
