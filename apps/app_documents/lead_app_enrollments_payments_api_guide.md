# Lead App — Enrollments & Payments API Guide

**Base URL:** `http://localhost:8188`

---

## Global List Endpoints

Flat read-only lists across all leads are available at:
- `GET /api/enrollments/` — All enrollments
- `GET /api/payments/` — All payments

See [Global List Endpoints Guide](lead_app_global_list_api_guide.md) for details.

## Branch Scoping

All list endpoints support `?branch_id=X`. **Staff/superusers** can pass it to filter; non-staff users are automatically scoped to their own branch. See [Lead App Overview](lead_app_overview.md#branch-scoping) for the full rules.

```
GET /api/leads/?branch_id=2
GET /api/enrollments/?branch_id=2
GET /api/leads/5/enrollments/?branch_id=2
```

## Enrollment Lifecycle

Enrollment `status` is a plain string — the API does not enforce transitions, but the intended workflow is:

```
pending ──► confirmed ──► active ──► completed
   │                         
   ├──► cancelled            
                              
active ──► dropped_out        
active ──► transferred        
```

| Status | Meaning |
|--------|---------|
| `pending` | Created, awaiting confirmation/down payment |
| `confirmed` | Confirmed by counselor (e.g., first payment received) |
| `active` | Student attending classes |
| `completed` | Course finished |
| `cancelled` | Cancelled before/at start |
| `dropped_out` | Student quit mid-course |
| `transferred` | Moved to another branch/batch |

> **Note:** Creating an enrollment does **not** automatically flip the lead's conversion state or create a student record. Those are separate manual steps:
> - Set lead status via `PATCH /api/leads/{id}/` (conversion flags `is_converted`/`converted_at` are system-managed/read-only).
> - Create the student profile via `POST /api/students/`, then optionally link it back by setting `student` on the enrollment.

## Enrollments

### Endpoints

All CRUD endpoints are nested under a specific lead.

| Method | Endpoint | Description | Access |
|--------|----------|-------------|--------|
| GET | `/api/leads/{lead_id}/enrollments/` | List enrollments (paginated) | Authenticated |
| POST | `/api/leads/{lead_id}/enrollments/` | Create enrollment | Staff or `lead.add_enrollment` permission |
| GET | `/api/leads/{lead_id}/enrollments/{id}/` | Get detail (includes computed fees) | Authenticated |
| PATCH | `/api/leads/{lead_id}/enrollments/{id}/` | Update | Staff or `lead.change_enrollment` permission |
| DELETE | `/api/leads/{lead_id}/enrollments/{id}/` | Delete | Staff or `lead.delete_enrollment` permission |

### Model Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | Auto-generated |
| `lead` | int (FK, read-only) | Auto-set from URL |
| `lead_name` | string (read-only) | Lead's full name |
| `course` | int (FK) | Course being enrolled in |
| `course_name` | string (read-only) | Course display name |
| `student` | int (FK, nullable) | Linked student profile ID |
| `student_name` | string (read-only) | Student display name |
| `batch` | int (FK, nullable) | CourseBatch ID — see `/api/course-batches/` |
| `batch_name` | string (read-only) | CourseBatch display name |
| `enrollment_date` | date | Date of enrollment |
| `status` | string | See options below |
| `listed_fee` | decimal | Base/catalog fee |
| `standard_discount` | decimal | Standard discount amount |
| `additional_discount` | decimal | Additional discount amount |
| `agreed_amount` | decimal | Net fee after discounts |
| `remarks` | text | Notes |
| `branch` | int (FK, nullable) | Branch owning this enrollment |
| `total_paid` | decimal (read-only) | Sum of successful payments |
| `pending_total` | decimal (read-only) | Sum of pending payments: recorded, not confirmed yet, and not in `total_paid`. A new payment can be at most `remaining_amount - pending_total`. |
| `remaining_amount` | decimal (read-only) | `agreed_amount - total_paid`, with money entries (charges, discounts, write-offs, refunds) counted |
| `is_full_paid` | bool (read-only) | `remaining_amount <= 0` |
| `created_by` | int (FK, read-only) | |
| `created_by_name` | string (read-only) | |
| `updated_by` | int (FK, read-only) | |
| `updated_at` | datetime (read-only) | |

**`status` options:** `pending`, `confirmed`, `active`, `completed`, `cancelled`, `dropped_out`, `transferred`

> **Computed fields** (`total_paid`, `pending_total`, `remaining_amount`, `is_full_paid`) are calculated from the payments — never sent by the client.

### POST `/api/leads/{lead_id}/enrollments/`

**Request:**
```json
{
    "course": 1,
    "batch": 2,
    "enrollment_date": "2026-07-21",
    "status": "active",
    "listed_fee": "50000.00",
    "standard_discount": "5000.00",
    "additional_discount": "2000.00",
    "agreed_amount": "43000.00",
    "student": null,
    "remarks": "Monthly installment plan"
}
```

**Response `201 Created`:**
```json
{
    "id": 1,
    "course_name": "Python Advanced",
    "lead_name": "Rahul Sharma",
    "student_name": null,
    "created_by_name": "Admin",
    "total_paid": "0.00",
    "pending_total": "0.00",
    "remaining_amount": "43000.00",
    "is_full_paid": false,
    "course": 1,
    "student": null,
    "batch": 2,
    "batch_name": "PY-2026-001",
    "enrollment_date": "2026-07-21",
    "status": "active",
    "listed_fee": "50000.00",
    "standard_discount": "5000.00",
    "additional_discount": "2000.00",
    "agreed_amount": "43000.00",
    "remarks": "Monthly installment plan",
    "created_at": "2026-07-21T12:00:00Z",
    "updated_at": "2026-07-21T12:00:00Z"
}
```

### PATCH `/api/leads/{lead_id}/enrollments/{id}/`

Partial update — send only the fields being changed. Read-only fields are ignored if sent.

**Request:**
```json
{
    "status": "confirmed",
    "agreed_amount": "42000.00"
}
```

**Response `200 OK`:** same shape as the POST response above (with updated values).

### Validation Errors — `400 Bad Request`

Required fields on create: `course`, `enrollment_date`, `listed_fee`, `agreed_amount`. Decimal fields must be strings or numbers; dates use `YYYY-MM-DD`, datetimes use ISO 8601.

```json
{
    "course": ["This field is required."],
    "agreed_amount": ["A valid number is required."]
}
```

Invalid enum value:
```json
{
    "status": ["\"finished\" is not a valid choice."]
}
```

Non-existent FK:
```json
{
    "course": ["Invalid pk \"999\" - object does not exist."]
}
```

Permission failures return `403 Forbidden` with `{"detail": ...}`; unknown IDs return `404 Not Found`.

### GET `/api/leads/{lead_id}/enrollments/` — List

**Query params:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `course` | int | Filter by course ID |
| `status` | string | Filter by status |
| `batch` | string | Filter by batch name |
| `enrollment_date__gte` | date | Enrolled after |
| `enrollment_date__lte` | date | Enrolled before |
| `ordering` | string | Order by `id`, `enrollment_date`, `status` |
| `page` | int | Page number |
| `page_size` | int | Items per page (max 100) |

---

## Payments (nested under Enrollment)

A flat read-only list across all enrollments/leads is available at `GET /api/payments/`.

### Endpoints

| Method | Endpoint | Description | Access |
|--------|----------|-------------|--------|
| GET | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/` | List payments (paginated) | Authenticated |
| POST | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/` | Record a payment | Staff or `lead.add_payment` permission |
| GET | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/` | Get payment detail | Authenticated |
| POST | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/request-correction/` | Ask for a correction, see [Payment corrections](#payment-corrections) | `lead.change_payment` permission |
| DELETE | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/` | Delete payment | Staff or `lead.delete_payment` permission |

A payment can't be changed with PATCH or PUT (`405 Method Not Allowed`). To fix a wrong one, ask for a correction: see [Payment corrections](#payment-corrections).

> The older `POST …/payments/{id}/edit/` and `POST …/payments/{id}/account/` no longer change a payment: they ask for a correction. See [Older addresses](#older-addresses).

### Model Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | Auto-generated |
| `enrollment` | int (FK, read-only) | Auto-set from URL |
| `amount` | decimal | Payment amount |
| `payment_date` | datetime | When paid |
| `payment_method` | string | `cash`, `esewa`, `khalti`, `bank_transfer`, `card`, `connectips` |
| `transaction_reference` | string | Bank ref, esewa txn, etc. |
| `status` | string | `pending`, `successful`, `failed`, `refunded`, `voided` |
| `notes` | text | |
| `branch` | int (FK, nullable, read-only) | Set to the recording user's branch context |
| `received_by` | int (FK, read-only) | Auto-set to the logged-in user |
| `received_by_name` | string (read-only) | |
| `waiting_correction` | object, nullable (read-only) | The correction waiting for approval: `id`, `summary`, `reason`, `requested_by`, `requested_by_name`, `created_at` |
| `rejected_correction` | object, nullable (read-only) | **Your own** correction when it was rejected: `id`, `summary`, `reason`, `reject_reason`, `decided_by_name`, `decided_at`. `null` for everyone else, and once a newer correction waits or is applied |
| `created_at` | datetime (read-only) | |

> Only `status: "successful"` payments count toward `total_paid` on the enrollment.

> **Invoice:** recording a payment with `status: "successful"` automatically generates an invoice and emails it to the student with configured CCs. See [Invoices Guide](invoice_app_apis_guide.md).

### POST `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/`

Required fields: `amount`, `payment_date`. `received_by` and `enrollment` are auto-set (logged-in user / URL).

**Request:**
```json
{
    "amount": "20000.00",
    "payment_date": "2026-07-21T12:00:00Z",
    "payment_method": "esewa",
    "transaction_reference": "ESEWA-12345",
    "status": "successful",
    "notes": "First installment"
}
```

**Response `201 Created`:**
```json
{
    "id": 7,
    "received_by_name": "Sita Rai",
    "amount": "20000.00",
    "payment_date": "2026-07-21T12:00:00Z",
    "payment_method": "esewa",
    "status": "successful",
    "transaction_reference": "ESEWA-12345",
    "notes": "First installment",
    "enrollment": 1,
    "received_by": 2,
    "branch": 1,
    "created_at": "2026-07-21T12:05:00Z"
}
```

**Validation error — `400 Bad Request`:**
```json
{
    "payment_date": ["This field is required."],
    "status": ["\"paid\" is not a valid choice."]
}
```
Recording a successful payment immediately reflects in the parent enrollment's computed `total_paid`, `remaining_amount`, and `is_full_paid`.

### GET `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/` — List

**Query params:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `payment_method` | string | Filter by method |
| `status` | string | Filter by status |
| `payment_date__gte` | datetime | Paid after |
| `payment_date__lte` | datetime | Paid before |
| `ordering` | string | Order by `payment_date` |
| `page` | int | Page number |
| `page_size` | int | Items per page (max 100) |

### DELETE `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/`

**Response:** `204 No Content`

---

## Payment corrections

A payment recorded wrong is corrected by two people: one asks, another approves. Nothing changes on the payment until it is approved.

| Method | Endpoint | Description | Access |
|--------|----------|-------------|--------|
| POST | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/request-correction/` | Ask for a correction | `lead.change_payment` |
| GET | `/api/payment-corrections/` | Inbox: list corrections (paginated) | `lead.approve_paymentchangerequest` |
| GET | `/api/payment-corrections/{id}/` | One correction | `lead.approve_paymentchangerequest` |
| POST | `/api/payment-corrections/{id}/approve/` | Approve and apply it | `lead.approve_paymentchangerequest`, and not the person who asked |
| POST | `/api/payment-corrections/{id}/reject/` | Reject it, with a reason | `lead.approve_paymentchangerequest`, and not the person who asked |
| POST | `/api/payment-corrections/{id}/withdraw/` | Take it back while it waits | Only the person who asked |

- The super admin has every right, but can't decide a correction they asked for either.
- Everything is limited to the current workspace (`X-Workspace` header). A payment or correction of another workspace is `404 Not Found`.

**`status`:**

| Status | Meaning |
|--------|---------|
| `waiting` | Waiting for approval. A payment has at most one. |
| `approved` | Approved and applied |
| `rejected` | Rejected; `reject_reason` says why |
| `outdated` | The payment was changed, voided or deleted first, so this can't be applied |
| `withdrawn` | Taken back by the person who asked |

### POST `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/request-correction/`

Send only the fields to change, and a `reason`. Only `pending` and `successful` payments can be corrected.

| Field | Type | Notes |
|-------|------|-------|
| `amount` | decimal | More than 0. At most what is left to pay, counting this payment's own amount as free and other pending payments as taken. Not less than what was refunded. |
| `payment_date` | datetime | At most one day ahead |
| `account` | int | A payment account in use |
| `transaction_reference` | string, nullable | `""` or `null` clears it |
| `notes` | text, nullable | `""` or `null` clears it |
| `reason` | text, **required** | Why |

The amount and account of a payment made online (Fonepay) can't be corrected.

**Request:**
```json
{
    "amount": "21000.00",
    "transaction_reference": "ESEWA-12346",
    "reason": "The eSewa slip says 21000"
}
```

**Response `201 Created`:**
```json
{
    "id": 3,
    "payment": 7,
    "enrollment": 1,
    "lead": 5,
    "lead_name": "Rahul Sharma",
    "course_name": "Python Advanced",
    "original_amount": "20000.00",
    "original_payment_date": "2026-07-21T12:00:00Z",
    "original_account": 2,
    "original_account_name": "eSewa",
    "original_transaction_reference": "ESEWA-12345",
    "original_notes": "First installment",
    "requested_amount": "21000.00",
    "requested_payment_date": "2026-07-21T12:00:00Z",
    "requested_account": 2,
    "requested_account_name": "eSewa",
    "requested_transaction_reference": "ESEWA-12346",
    "requested_notes": "First installment",
    "summary": ["Amount: NPR 20,000 → NPR 21,000", "Reference: ESEWA-12345 → ESEWA-12346"],
    "reason": "The eSewa slip says 21000",
    "status": "waiting",
    "status_display": "Waiting for approval",
    "requested_by": 2,
    "requested_by_name": "Sita Rai",
    "decided_by": null,
    "decided_by_name": null,
    "decided_at": null,
    "reject_reason": "",
    "created_at": "2026-07-22T09:00:00Z",
    "updated_at": "2026-07-22T09:00:00Z",
    "can_decide": false,
    "can_withdraw": true
}
```

- `original_*` are the payment's values when it was asked, `requested_*` what they become. A field that doesn't change has the same value in both.
- `payment` becomes `null` if the payment is deleted later.
- `can_decide` and `can_withdraw` are for the signed-in user: use them to show the buttons.

**Errors — `400 Bad Request`:**
```json
{"reason": ["Say why the payment is corrected."]}
```
```json
{"amount": ["This is more than what is left to pay (NPR 23,000). Check the amount."]}
```
```json
{"detail": "Nothing changed. Change a value first."}
```
```json
{"detail": "A correction of this payment is already waiting. Decide or withdraw it first."}
```

### GET `/api/payment-corrections/` — List

Newest first, every status. Each row has the shape above.

| Parameter | Type | Description |
|-----------|------|-------------|
| `status` | string | `waiting`, `approved`, `rejected`, `outdated`, `withdrawn` |
| `lead` | int | Lead ID |
| `enrollment` | int | Enrollment ID |
| `payment` | int | Payment ID |
| `page` | int | Page number |
| `page_size` | int | Items per page (max 100) |

### POST `/api/payment-corrections/{id}/approve/`

No body. **Response `200 OK`:** the correction, with `status: "approved"`, `decided_by` and `decided_at`.

In one step:
- The payment takes the new values.
- The enrollment's history gets a `correct_payment` row ("Payment corrected") with the values before and after, the reason, who asked and who approved.
- When the **amount or date** of a successful payment changes, its receipt is cancelled and a new one, with a new number, is made and emailed. Another account, reference or note keeps the receipt.

**Errors — `400 Bad Request`:**

The payment changed, or was voided or deleted, since it was asked. The correction becomes `outdated`:
```json
{"detail": "The payment changed since this was asked. This correction is now outdated: ask for a new one."}
```
The amount no longer fits what is left to pay. The correction keeps waiting:
```json
{"amount": ["This is more than what is left to pay (NPR 20,000). Check the amount."]}
```
It was decided before:
```json
{"detail": "This correction was already approved."}
```

**`403 Forbidden`** for your own request:
```json
{"detail": "You asked for this correction, so someone else has to decide it."}
```

### POST `/api/payment-corrections/{id}/reject/`

**Request:**
```json
{"reason": "The bank shows 20000"}
```
**Response `200 OK`:** the correction, with `status: "rejected"` and `reject_reason`. Without a reason: `400` with `{"reason": [...]}`. Your own request: `403`, as above.

### POST `/api/payment-corrections/{id}/withdraw/`

No body. **Response `200 OK`:** the correction, with `status: "withdrawn"`. Anyone but the person who asked gets `403`; one already decided gets `400`.

### Notifications

When a correction is asked for, everyone who can approve it and open the workspace gets "Payment correction to approve", except the person who asked. When it is approved or rejected, the person who asked gets "Payment correction approved" or "Payment correction rejected". The link is `/leads/{lead}?enrollment={enrollment}`.

### Older addresses

These changed a payment at once, without a second person. They still take the same body, but now only ask for a correction, and need `lead.change_payment`. Use `request-correction` in new code.

| Endpoint | Body | Before | Now |
|----------|------|--------|-----|
| `POST …/payments/{id}/edit/` | The fields to change, and `reason` | `200` `{"applied": true, …}`, or `202` for someone with only `lead.add_paymentchange` | Always `202` `{"applied": false, "change": {the correction}, "payment": {the payment, unchanged}}` |
| `POST …/payments/{id}/account/` | `account`, `reason` | `200`, the payment in its new account | `202`, the payment unchanged, with `waiting_correction` set |

- `lead.add_paymentchange` no longer lets someone ask. Roles still hold it, so the Roles screen lists it as not used any more.
- `change.id` is the id of a **payment correction**: approve, reject or withdraw it under `/api/payment-corrections/`, not `/api/payment-changes/`.
- The account of a payment made online (Fonepay) can't be changed at `account/` any more, as with `edit/`.
- `/api/payment-changes/` keeps the edits made before this. One still waiting can be approved or rejected with `lead.approve_paymentchangerequest` by someone who didn't ask for it, or cancelled by the person who asked.
