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
| `remaining_amount` | decimal (read-only) | `agreed_amount - total_paid` |
| `is_full_paid` | bool (read-only) | `remaining_amount <= 0` |
| `created_by` | int (FK, read-only) | |
| `created_by_name` | string (read-only) | |
| `updated_by` | int (FK, read-only) | |
| `updated_at` | datetime (read-only) | |

**`status` options:** `pending`, `confirmed`, `active`, `completed`, `cancelled`, `dropped_out`, `transferred`

> **Computed fields** (`total_paid`, `remaining_amount`, `is_full_paid`) are calculated from successful payments — never sent by the client.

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
| DELETE | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/` | Delete payment | Staff or `lead.delete_payment` permission |
| POST | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/request-change/` | Ask for a payment to be corrected | `lead.change_payment` permission |
| POST | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/confirm/` | Confirm a pending payment | `lead.change_payment` permission |
| POST | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/void/` | Void a payment (with a reason) | `lead.change_payment` permission |
| POST | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/account/` | Move a payment to another account (with a reason) | `lead.change_payment` permission |
| POST | `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/receipt/` | Issue a new receipt after the old one was cancelled | `lead.change_payment` permission |

> **Payments are never edited directly.** `PATCH` and `PUT` on a payment return `405 Method Not Allowed`. To change the amount, date, account, reference or notes, ask for a correction (`request-change`), which someone else approves or rejects. Voiding a payment and recording a new one is still available as a separate action.

### Payment corrections

A correction request keeps only the fields that change plus a snapshot of the payment when it was asked. A payment can have **one waiting request at a time**; voided, failed and refunded payments cannot get one.

#### POST `/api/leads/{lead_id}/enrollments/{enrollment_id}/payments/{id}/request-change/`

Needs `lead.change_payment`. Send any of `amount`, `payment_date` (ISO 8601), `account` (account id), `transaction_reference` and `notes` — only the fields being changed — plus a required `reason`.

**Request:**
```json
{
    "amount": "21000.00",
    "notes": "Entered 12000 instead of 21000",
    "reason": "Typo on the receipt"
}
```

**Response `201 Created`:**
```json
{
    "id": 4,
    "enrollment": 1,
    "payment": 7,
    "lead": 12,
    "lead_name": "Sita Rai",
    "student_name": "Sita Rai",
    "course_name": "Full Stack Development",
    "payment_status": "successful",
    "changes": {"amount": "21000.00", "notes": "Entered 12000 instead of 21000"},
    "snapshot": {
        "amount": "12000.00",
        "payment_date": "2026-07-21T12:00:00+00:00",
        "account": 2,
        "transaction_reference": "ESEWA-12345",
        "notes": "",
        "status": "successful"
    },
    "reason": "Typo on the receipt",
    "status": "pending",
    "status_display": "Waiting for approval",
    "requested_by": 5,
    "requested_by_name": "Sita Rai",
    "decided_by": null,
    "decided_by_name": null,
    "decided_at": null,
    "reject_reason": "",
    "created_at": "2026-07-21T12:05:00Z"
}
```

Refusals (`400`): nothing changed, amount too high for what is left to pay (including the payment's own current amount and counting pending payments), invalid date or inactive account, a waiting request already exists, or payment status can't be corrected. Field errors are returned under their field name; other refusals under `detail`.

#### GET `/api/payment-changes/`

Needs `lead.approve_paymentchangerequest`. Newest first. Query params: `status` (`pending`, `approved`, `rejected`, `outdated`), `payment`, `enrollment`, `page`, `page_size`. Filtering `?status=pending` gives the waiting inbox. The list is scoped to the current workspace; a request from another workspace returns `404`.

#### POST `/api/payment-changes/{id}/approve/`

Needs `lead.approve_paymentchangerequest`. Applies the correction in one transaction and returns the request with `status: "approved"`. The requester can never approve or reject their own request (even as super admin), and nobody can approve a request twice.

- Rechecks the amount at approval time.
- If the payment changed, was voided or deleted since the snapshot, the request is marked `outdated` and the call returns `400`.
- When the amount or date changes, the active receipt is cancelled and a new receipt is issued (and emailed). A reference- or notes-only change keeps the receipt.
- Records a `Payment corrected` enrollment history row with before/after values, the reason, and both the requester's and approver's names.
- If the payment is voided or deleted while a request is waiting, the request becomes `outdated`.

#### POST `/api/payment-changes/{id}/reject/`

Needs `lead.approve_paymentchangerequest`. Body `{"reason": "..."}` is required. Returns the request with `status: "rejected"` and `reject_reason`. The payment is unchanged.

#### POST `/api/payment-changes/{id}/withdraw/`

Only the person who asked can withdraw their waiting request. Returns the request with `status: "rejected"` and `reject_reason: "Withdrawn by the requester."`.

> **Payment row fields for corrections:** `pending_change` (id of the waiting request or `null`), `pending_change_by` (id of the requester or `null`), `latest_correction` (newest approved correction with `changes`, `snapshot`, reason and both names, or `null`) and `my_rejected_change` (the signed-in user's own rejected request and `reject_reason`, when there is one).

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
| `pending_change` | int or null (read-only) | Waiting correction request id |
| `pending_change_by` | int or null (read-only) | Who asked for the waiting correction |
| `latest_correction` | object or null (read-only) | Newest approved correction, for the Corrected marker |
| `my_rejected_change` | object or null (read-only) | The signed-in user's own rejected request and its reason |
| `created_at` | datetime (read-only) | |

> Only `status: "successful"` payments count toward `total_paid` on the enrollment; pending payments count toward `pending_total` (and both are subtracted from what can be taken next).

> **Invoice side-effects:** recording a payment with `status: "successful"` generates an invoice and emails it automatically. Approving a correction that changes the amount or date cancels the old receipt and issues a new one.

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
