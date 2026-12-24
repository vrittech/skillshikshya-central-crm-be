# Frontend guide: JRP price, joins as, OTJ, repeat seats, change course

This guide covers the backend work on branch `feat/otj-jrp-repeat-course-change`. It lists every endpoint and field the frontend needs, with the screens that use them. The playground artifact `artifacts/final_crm/index.html` shows the intended screens, and this guide refers to its pages by name.

Everything here is added to the existing API. Existing screens keep working unchanged; they just get new fields.

---

## 1. What is new, in one table

| Feature | What the user sees | Backend |
|---|---|---|
| JRP price | A course has a normal price and a JRP price (for example 30,000 and 90,000). | `Course.jrp_amount` |
| Joins as | A lead or enrollment is **Normal**, **JRP** or **OTJ**. The listed fee follows: full amount, JRP amount, or 0. | `join_type` on leads and enrollments |
| OTJ | Partner colleges or companies, their OTJ batches, the students in them, and bulk payments by the partner. Each student is given a course (the batch is optional), one by one or for ticked rows. Students of a completed OTJ batch show on the Ledger page. | New app: `/api/otj-*` |
| Repeat seat | A student sits the same course again in another batch. No new fee; the money stays on the first batch. | `POST …/enrollments/{id}/repeat/` |
| Change course | A student moves to another course. What they paid stays on the old course and counts toward the new one. | `POST …/enrollments/{id}/change-course/` with a preview |
| Change batch | Same course, another batch. **This already exists:** use **Move** (`POST …/move/`). The money stays on the first batch. | Existing |
| Batch page sections | Separate tables: Students, JRP students, OTJ students, Repeat, plus Changed course. | New fields on `GET /api/course-batches/{id}/students/` |
| Revenue with or without OTJ | The dashboard revenue card toggles between with and without OTJ. | New fields on `GET /api/reports/revenue/` |
| Delete batch, student, payment, certificate | Permanent deletes with a warning first. A batch or student takes its enrollments, payments and certificates with it. | `DELETE` on each, plus `delete-check` previews (8.1, 8.2) |

---

## 2. Conventions (same as the rest of the API)

- **Auth and workspace:** use the same cookies and `X-Workspace` header as every other call. Partners, OTJ batches and courses belong to the workspace the request is in.
- **Money:** amounts are sent and returned as **strings** with 2 decimals, for example `"30000.00"`. Send amounts as strings or numbers.
- **Errors:**
  - Field problems: `400` with `{"field": ["message"]}`.
  - Actions that can't run now: `400` with `{"detail": "message"}`.
  - Every message is written for the user, so show it as it is.
- **Permissions:** staff can do everything. For other users:
  - **Reads:** `otj.view_partner`, `otj.view_otjbatch`, `otj.view_otjmember`, `otj.view_otjpayment`.
  - **Writes:** the matching `add_`, `change_` and `delete_` rights.
  - **Assign/unassign a member:** `otj.change_otjmember` **and** `lead.change_enrollment`.
  - **Repeat and change course:** `lead.change_enrollment`.
  - A missing right gives `403`. Hide the buttons the user can't use. The role screen (`GET /api/permissions/`) now lists the OTJ rights, so admins can give them to roles.
- **Lists** under `/api/otj-*` are paginated like the others: `{count, next, previous, results}`. The one exception is `GET /api/otj-batches/{id}/members/`, which returns a plain array.

---

## 3. JRP price on courses

### Course form (Courses page)

Add a **JRP price** field next to **Full amount**.

- Field: `jrp_amount` (string, or `null`). `null` means the course takes no JRP students.
- `GET/POST/PATCH /api/courses/` and `/api/courses/{id}/` read and write it.
- Validation: below 0 gives `{"jrp_amount": ["A price can't be below 0."]}`.
- The artifact's "3× normal" button only fills the field on the frontend (`full_amount * 3`); the backend does nothing special for it.

```json
{ "id": 4, "name": "MERN Stack", "full_amount": "30000.00", "jrp_amount": "90000.00", "...": "..." }
```

In course lists, show the JRP price, or "—" when it is `null`.

---

## 4. Joins as: Normal, JRP, OTJ

### 4.1 On leads

`join_type` is now a field on leads, with values `"normal"` (the default), `"jrp"` and `"otj"`.

- **Read:** `GET /api/leads/` and `GET /api/leads/{id}/` return `join_type` and `join_type_display` (`"Normal"`, `"JRP"`, `"OTJ"`).
- **Write:** `PATCH /api/leads/{id}/ {"join_type": "jrp"}`. Use this for the "Joins as" choice on the lead form and in the lead sheet.
- **OTJ leads** are made by the OTJ page (section 5). Their rows carry an `otj` list:
  ```json
  "otj": [
    {"member": 12, "otj_batch": 3, "otj_batch_name": "BIT 2026", "partner": 1, "partner_name": "Texas College", "fee": "15000.00"}
  ]
  ```
  The list is newest first and empty for leads that aren't OTJ. Show `partner_name · otj_batch_name` under the phone in the leads table.

**New lead list filters:**

| Query | Meaning |
|---|---|
| `?join_type=normal\|jrp\|otj` | The "joins as" chips on the leads page |
| `?otj_partner=<partner id>` | OTJ leads of one partner |
| `?otj_batch=<otj batch id>` | OTJ leads of one OTJ batch |

### 4.2 On enrollments (Convert to student dialog)

The existing endpoints stay:
- `POST /api/leads/{lead}/enrollments/enroll/` adds and confirms in one step (used by **Convert to student**).
- `POST /api/leads/{lead}/enrollments/` adds a pending enrollment.
- `POST /api/students/{id}/enroll/` enrolls from the student page.

They now take `join_type`:

| Body field | Notes |
|---|---|
| `join_type` | `"normal"`, `"jrp"` or `"otj"`. **Left out: the lead's own `join_type`.** |
| `listed_fee` | Read-only. The server sets it: full amount (normal), JRP amount (JRP), or 0 (OTJ). |
| `agreed_amount` | **Now optional.** Left out, it is the listed fee less the discounts. You can still send it, as today. |
| `standard_discount`, `additional_discount` | As today. For OTJ they are forced to 0. |

**Convert dialog behavior (artifact: "Joins as" segmented control):**

1. Preselect "Joins as" from `lead.join_type`.
2. Work out the listed fee to show:
   - Normal: `course.full_amount`
   - JRP: `course.jrp_amount`
   - OTJ: 0
3. If the user picks JRP and `course.jrp_amount` is `null`, disable Confirm and show "This course has no JRP price". The artifact offers to open the course form here. If sent anyway, the server answers `{"join_type": ["This course has no JRP price. Set its JRP amount on the course first."]}`.
4. **OTJ:**
   - Hide the payment section (Amount, Full, Reference, account, Balance/Split, due dates) and send no `first_payment` and no `due_dates`.
   - Show the partner and OTJ batch instead, from `lead.otj[0]`.
   - The batch is optional: an OTJ student can be converted without a course batch and placed later.
   - The server confirms with no payment.
   - If the lead isn't in any OTJ batch, it answers `{"join_type": ["Add them to a partner's OTJ batch first (OTJ page)."]}`.
5. Normal and JRP keep today's rule: something must be paid to confirm.

**OTJ enrollments:**
- They get no fee invoice and no "enrollment confirmed" email; the partner is billed, not the student.
- Payments on them are refused: "This is an OTJ student: the partner pays. Record it on the partner's OTJ batch." Hide **Record payment** for `join_type == "otj"`.

**After confirm, `join_type` is fixed.** A PATCH gives "Normal, JRP or OTJ is fixed once the enrollment is confirmed. Use Change course."

### 4.3 New fields on every enrollment response

`GET /api/leads/{lead}/enrollments/` and `/{id}/` (and every action that returns an enrollment) now include:

| Field | Meaning |
|---|---|
| `join_type`, `join_type_display` | Normal, JRP or OTJ |
| `is_repeat` | `true` for a repeat seat (section 6) |
| `repeat_of` | Repeat seat only: id of the first enrollment, which holds the money |
| `repeat_of_batch_name` | Repeat seat only: that enrollment's batch name |
| `repeats` | On a first enrollment: its live repeat seats, `[{id, batch, batch_name, status}]` |
| `changed_from` | Made by Change course: id of the old enrollment |
| `changed_from_course_name` | The old course's name, for "NPR X paid on Python" |
| `changed_to` | On an old enrollment: `{id, course, course_name}` of the new one, or `null` |
| `credits_total` | Paid on the earlier course and counted here |
| `moved_out_total` | On the old enrollment: the part of its fee dropped when the student left |
| `otj` | OTJ enrollment: `{member, otj_batch, otj_batch_name, partner, partner_name}`, else `null` |

`remaining_amount` already includes the credit, so use it as "Due" everywhere.

**Global enrollment list filters** (`/api/leads/{lead}/enrollments/`):
- `?join_type=jrp` (also `join_type__in=jrp,otj`)
- `?is_repeat=true|false`

---

## 5. OTJ section

New sidebar item **OTJ**. Its pages:
- **Partners list:** the "+ Manage partners" sheet.
- **Partner page:** the partner's OTJ batches.
- **OTJ batch page:** members, payments, and Assign.

### 5.1 Partners: `/api/otj-partners/`

| Method | URL | Notes |
|---|---|---|
| GET | `/api/otj-partners/?search=&is_active=true` | `search` matches name, contact person, phone and email |
| POST | `/api/otj-partners/` | Create |
| GET / PATCH | `/api/otj-partners/{id}/` | |
| DELETE | `/api/otj-partners/{id}/` | Only with no OTJ batches. Otherwise: "This partner has OTJ batches, so it stays. Switch it off instead." Offer **Switch off** (`PATCH {"is_active": false}`). |

Body / response:

```json
{
  "id": 1,
  "name": "Texas College",
  "kind": "college",
  "address": "Mitrapark, Kathmandu",
  "phone": "014000000",
  "email": "info@texas.edu.np",
  "contact_person": "Ram Shrestha",
  "contact_phone": "9800000000",
  "notes": "",
  "is_active": true,
  "batches_count": 2,
  "totals": {"members": 40, "fee": "600000.00", "paid": "450000.00", "due": "150000.00"},
  "created_by": 3, "created_by_name": "Training", "created_at": "…", "updated_at": "…"
}
```

- `kind` is `"college"`, `"company"` or `"other"`. Only `name` is required, and names are unique, ignoring case ("A partner with this name already exists.").
- `totals` covers all of the partner's batches. Use it on the partner cards: students, fee, paid and due.

### 5.2 OTJ batches: `/api/otj-batches/`

| Method | URL | Notes |
|---|---|---|
| GET | `/api/otj-batches/?partner=<id>&status=running&search=` | |
| POST | `/api/otj-batches/` | `partner` is required; a switched-off partner is refused |
| GET / PATCH | `/api/otj-batches/{id}/` | `partner` can't change after creation |
| DELETE | `/api/otj-batches/{id}/` | Only with no members. Otherwise "…Close it instead." (`PATCH {"status": "closed"}`) |
| POST | `/api/otj-batches/{id}/assign-many/` | Ticked members get a course (5.4.1) |
| POST | `/api/otj-batches/{id}/unassign-many/` | Ticked members leave their course (5.4.1) |
| POST | `/api/otj-batches/{id}/remove-many/` | Ticked members leave the OTJ batch (5.4.1) |

```json
{
  "id": 3, "partner": 1, "partner_name": "Texas College",
  "name": "BIT 2026", "start_date": "2026-11-01", "end_date": null,
  "fee_per_student": "15000.00",
  "status": "running",
  "completed_at": null,
  "notes": "",
  "totals": {"members": 20, "fee": "300000.00", "paid": "225000.00", "due": "75000.00"},
  "assigned_count": 12,
  "seated_count": 9,
  "created_at": "…", "updated_at": "…"
}
```

- `status` is `upcoming`, `running`, `closed` or `completed`. Change it with `PATCH {"status": "…"}`.
  - **Closed:** takes no new members. Payments can still be recorded.
  - **Completed:** the program is over. It takes no new members, payments can still be recorded, and **its members show on the leads' Ledger page** (5.7).
  - Setting another status again (for example `running`) reopens it and takes its members off Ledger.
- `completed_at` is set by the server when the status becomes `completed`, and cleared when it changes back. It is read-only.
- `fee_per_student` is the default fee for each new member. Each member can have their own fee (5.3).
- `assigned_count` is how many members have a course, with or without a course batch. `seated_count` is how many of them sit in a course batch. Show them as "12 of 20 have a course · 9 in batches".

### 5.3 Members (students in an OTJ batch)

A member is a lead in an OTJ batch, with the fee the partner pays for them.

**List the members of one batch** (OTJ batch page table):

`GET /api/otj-batches/{id}/members/` returns a plain array:

```json
[
  {
    "id": 12,
    "otj_batch": 3, "otj_batch_name": "BIT 2026",
    "partner": 1, "partner_name": "Texas College",
    "lead": 88, "name": "Asha Rai", "phone": "9800000001", "email": null,
    "reference_number": "LD-2026-000088",
    "is_student": true,
    "fee": "15000.00", "paid": "10000.00", "due": "5000.00",
    "enrollment": {
      "id": 140, "status": "confirmed",
      "course": 2, "course_name": "Python with Django",
      "current_batch": 9, "current_batch_name": "Batch 15"
    },
    "notes": "",
    "created_at": "…"
  }
]
```

`enrollment` is `null` when the member has no course; show "Not assigned". When `enrollment.current_batch` is `null`, the member has a course but no batch yet; show the course name with "No batch yet".

**Members across batches:** `GET /api/otj-members/`, paginated. Filters:
- `?otj_batch=`, `?partner=`, `?lead=`
- `?assigned=true|false` (has a course or not, with or without a batch)
- `?seated=true|false` (sits in a course batch or not)
- `?search=` (name, phone, email)

**Add one member** (the "Add student" form):

`POST /api/otj-batches/{id}/members/`

```json
{"full_name": "Asha Rai", "phone": "9800000001", "email": "", "course": 2, "fee": "15000"}
```
or, for an existing lead:
```json
{"lead": 88}
```

- If a lead with that phone already exists, it is used instead of making a duplicate. The response has `"lead_was_made": true|false`; you can show "Existing lead added" when it is false.
- `course` (optional) becomes the new lead's primary course. `fee` (optional) defaults to the batch's `fee_per_student`.
- The lead becomes `join_type: "otj"`, unless it is already a student.
- Refusals: "… is already in BIT 2026.", "BIT 2026 is closed. Open it again to add students.", "BIT 2026 is completed. Open it again to add students.", "Texas College is switched off…".

**Add many** (bulk paste: one student per line, `name, phone, email`):

`POST /api/otj-batches/{id}/add-many/`

```json
{"rows": [{"full_name": "Asha Rai", "phone": "9800000001", "email": ""},
          {"full_name": "Bikash KC", "phone": "9800000002"}],
 "fee": "15000", "course": 2}
```

- **All or nothing.** Any bad row refuses the whole list, with row numbers counted from 1. Example: "Fix these and try again: row 2: the same phone as row 1; row 3: give a name and a phone number."
- Show the message and keep the pasted text so the user can fix it.
- Response (201): `{"added": 2, "new_leads": 1, "members": [ …member objects… ]}`.
- Parsing the pasted text into `rows` is the frontend's job.

**Change a member's fee or notes:** `PATCH /api/otj-members/{id}/ {"fee": "12000", "notes": "…"}`. The fee can't go below what the partner already paid ("The partner already paid … The fee can't be less.").

**Remove a member:** `DELETE /api/otj-members/{id}/` (204). Refused once the partner has paid for them, or while they have a course ("This student has a course. Take them out of it first (Not assigned).").

### 5.4 Assign a course (the batch is optional)

**For now the team picks only the course.** The course batch is optional: leave it out, and the member gets the course with no seat yet. A batch can be given later, from the same Assign dialog or from the student's **Join batch**.

The dialog picks the **course first**. Then, optionally, one of that course's batches, with "No batch yet" as the default. "Not assigned" takes them out of the course.
- Courses: `GET /api/courses/`.
- Batches of one course: `GET /api/course-batches/?course=<id>` (existing). Show only upcoming and running batches with seats left; the server refuses closed and full ones anyway.

`POST /api/otj-members/{id}/assign/`

```json
{"course": 2, "reason": ""}
```
or with a batch:
```json
{"course": 2, "course_batch": 9, "shift": null, "reason": ""}
```

- `course` is required. It may be left out only when `course_batch` is sent; the batch's course is then used.
- `course_batch` (optional) must be a batch of `course`: "Batch 9 is not a batch of Python."
- `shift`: send it only with a batch that has more than one shift (as with Join batch).
- Returns the member object with its updated `enrollment`. `enrollment.current_batch` is `null` when no batch was given.

What the server does:

| Member's situation | Course only | Course and batch |
|---|---|---|
| No course yet | An OTJ enrollment (fee 0) is made and confirmed, with no seat. The lead becomes a student. | The same, seated in the batch. |
| Already in this course | Refused: "Asha Rai already takes Python." | Moves to the batch, or joins it, or resumes into it when paused. |
| In another course | **Change course** to the new course, with no seat. The partner keeps paying. | **Change course**, seated in the batch. |

**Not assigned:** `POST /api/otj-members/{id}/unassign/ {"reason": "Left the program"}`. The reason is required. Their OTJ enrollment is cancelled (no money is on it) and `enrollment` becomes `null`. It works with or without a batch. A member with no course is refused: "This student has no course."

Errors use the same messages as the batch actions ("Batch 15 is full (20 of 20 seats)…", "…has more than one shift. Pick the shift.").

### 5.4.1 Bulk actions on ticked rows

The OTJ batch page's members table gets a checkbox on each row and a "tick all" box in the header. With rows ticked, show a bar with these actions:

| Action | Call | Body |
|---|---|---|
| Assign course | `POST /api/otj-batches/{id}/assign-many/` | `{"members": [12, 13, 14], "course": 2, "course_batch": null, "reason": ""}` |
| Not assigned | `POST /api/otj-batches/{id}/unassign-many/` | `{"members": [12, 13], "reason": "Left the program"}` |
| Remove from OTJ batch | `POST /api/otj-batches/{id}/remove-many/` | `{"members": [12, 13]}` |
| Record payment | `POST /api/otj-payments/` (5.5, existing) | One line per ticked member, prefilled with each one's `due` |

Rules:

- **All or nothing.** If one ticked member is refused, nothing changes. The message starts with that student's name, for example "Chandra Lama: Python 16 is full (2 of 2 seats)…". Show it and keep the rows ticked.
- `members` must all be in this OTJ batch, each once. Otherwise: "Some of the ticked students are not in BIT 2026. Reload and try again." or "A student is in the list twice."
- **Assign course:** the same rules as the single Assign (5.4), with `course` and an optional `course_batch` and `shift`. Members already in that course (and in that batch, when one is given) are **skipped**, not refused.
- **Not assigned:** the reason is required. Members with no course are skipped.
- **Remove:** refused for anyone the partner has paid for or who has a course (the same as the single remove).

Responses (200):

```json
{"assigned": 2, "skipped": [{"member": 12, "name": "Asha Rai"}], "members": [ "…updated member objects…" ]}
```

- `unassign-many` returns `{"unassigned": 2, "skipped": […], "members": […]}`.
- `remove-many` returns `{"removed": 2}`.
- Show "2 assigned, 1 skipped (already in Python): Asha Rai", then refetch the members list (or merge `members`).

Permissions:
- **Assign and Not assigned:** `otj.change_otjmember` and `lead.change_enrollment`, the same as the single actions.
- **Remove:** `otj.delete_otjmember`.

### 5.5 Partner payments (one or many students)

The partner pays in bulk. One payment is split into lines, one per student.

**Record:** `POST /api/otj-payments/`

```json
{
  "partner": 1,
  "payment_date": "2026-12-23",
  "account": 2,
  "reference": "CHQ-00123",
  "note": "First instalment",
  "lines": [
    {"member": 12, "amount": "15000"},
    {"member": 13, "amount": "5000"}
  ]
}
```

To pay everything still due in one OTJ batch (the artifact's "Pay all due" shortcut):

```json
{"partner": 1, "otj_batch": 3, "pay_full_due": true, "payment_date": "2026-12-23", "account": 2}
```

Rules (refused with `{"detail": "…"}` listing every problem):
- Each member must belong to the partner.
- Each amount must be above 0 and no more than that member's `due`.
- A member can't be in the list twice.
- `account` uses the existing Payment accounts (`GET /api/payment-accounts/`). It is optional, like `reference` and `note`.
- `payment_date` defaults to today.

**Response:**

```json
{
  "id": 7, "partner": 1, "partner_name": "Texas College",
  "otj_batch": 3, "otj_batch_name": "BIT 2026",
  "amount": "20000.00", "payment_date": "2026-12-23",
  "account": 2, "account_name": "Nabil Bank",
  "reference": "CHQ-00123", "note": "First instalment",
  "received_by": 3, "received_by_name": "Training", "created_at": "…",
  "voided_at": null, "voided_by": null, "voided_by_name": null, "void_reason": "",
  "lines": [
    {"id": 20, "member": 12, "name": "Asha Rai", "otj_batch": 3, "amount": "15000.00"},
    {"id": 21, "member": 13, "name": "Bikash KC", "otj_batch": 3, "amount": "5000.00"}
  ]
}
```

`otj_batch` is set when every line is from one batch, otherwise `null`.

**List:** `GET /api/otj-payments/`, with filters `?partner=`, `?otj_batch=`, `?member=` and `?voided=false`, and ordering `?ordering=-payment_date`. Use `?member=` for one student's payment history.

**Void:** `POST /api/otj-payments/{id}/void/ {"reason": "Cheque bounced"}`. A reason is required. Payments are never edited or deleted: to fix a wrong one, void it and record a new one. Show voided payments struck through, with the reason.

**Payment dialog (artifact):**
1. Pick the partner, then an OTJ batch (optional filter).
2. Show a row per member with an amount input prefilled with `due`.
3. A **Pay all due** toggle sends `pay_full_due`.
4. Show the total, and on success refresh the members list (paid and due change).

### 5.6 OTJ in the lead's history

The lead and student history (`GET /api/leads/{id}/timeline/`, existing) now has a kind **`otj`**. Add an "OTJ" chip to the history filter (`?kind=otj`).

| Title | When | `detail` / `before` / `after` |
|---|---|---|
| Added to OTJ batch | Added one by one or in bulk | "Texas College · BIT 2026" (plus "Added in bulk"); `after: {"Fee": "15000.00"}` |
| OTJ fee changed | `PATCH` fee | `before: {"Fee": "15000.00"}`, `after: {"Fee": "12000.00"}` |
| Given a course | Assign (one or bulk) | `after: {"Course": "Python", "Batch": "Batch 15"}`, with `"Batch": ""` when no batch was given; `before` holds the old course and batch when there was one |
| Taken out of the course | Not assigned (one or bulk) | The reason in `detail`; `before: {"Course", "Batch"}` |
| Removed from OTJ batch | `DELETE` member | The partner and batch names are kept, so the row still reads right later |

- The `otj` kind needs `otj.view_otjmember`.
- Partner payments show under the existing **`money`** kind (needs `lead.view_payment`): "Paid by partner" with `amount` (that student's share), and "Partner payment voided" with the reason.
- Repeat seats ("Repeat seat") show under `batch`, and Change course ("Course changed") under `enrollment`, in the same history.

### 5.7 Completed OTJ students on the Ledger page

When an OTJ batch is set to **completed** (5.2), all its members show on the leads' **Ledger** page (`GET /api/leads/ledger/`), whether or not they became students. Old-sheet leads stay there as before.

- **Who:** every member of a completed OTJ batch, except leads closed as dead or parked. Students are included: most OTJ members became students when they were given a course.
- **Reopen:** setting the OTJ batch back to running (or any other status) takes its members off Ledger.
- **Only the Ledger page:** the leads list's `?ledger=true` filter, the stage counts and the reports still mean old-sheet leads only.

**List** `GET /api/leads/ledger/` (existing). It takes the same filters and paging as before, plus:

- `?ledger_source=sheet` for old-sheet leads only, or `?ledger_source=otj` for completed OTJ students only. Add these as chips: "All · From sheet · OTJ completed".
- The order is newest first by `ledger_date`.

New fields on each row:

```json
{
  "id": 2775, "full_name": "Asha Rai", "phone": "9800000001",
  "ledger_at": null,
  "ledger_date": "2026-12-24T05:10:00Z",
  "ledger_source": "otj",
  "is_student": true,
  "otj": {
    "member": 12, "otj_batch": 3, "otj_batch_name": "BIT 2026",
    "partner": 1, "partner_name": "Texas College",
    "completed_at": "2026-12-24T05:10:00Z"
  },
  "sheet": null, "sheet_rows_count": 0
}
```

- `ledger_source` is `"sheet"` or `"otj"`.
- `ledger_date` is the date to show in the Date column: the sheet date (`ledger_at`) for sheet leads, or when the OTJ batch was completed.
- `otj` is `null` for sheet leads. For OTJ rows, show "OTJ · Texas College · BIT 2026" where the sheet columns (call status, highlight, remarks) would be.
- `is_student`: show a "Student" badge.
- `sheet` is `null` and `sheet_rows_count` is 0 for OTJ rows, so hide the sheet-row popover.

**Counts** `GET /api/leads/ledger-options/` (existing):
- `total` now counts every lead on Ledger: sheet leads plus completed OTJ students.
- New: `sheet` (old-sheet leads) and `otj_completed` (completed OTJ students).
- The sheet filters (`highlight`, `call_status`, `course`, `years`, `enrolled`) still count sheet leads only. Picking one of them leaves the OTJ rows out, since those have no sheet rows.

**Export** `GET /api/leads/ledger/export/` (existing) includes the OTJ rows too. Their Remarks column reads "OTJ: Texas College · BIT 2026 (completed)".

---

## 6. Repeat seat

A student who already paid for a course (in Batch 14) sits it again in Batch 15:
- No new invoice and no fee. The payment stays on Batch 14.
- Batch 15 shows them in its **Repeat** table with a Repeat tag.
- If something is still due, it is paid on the first enrollment.

### 6.1 Before enrolling: does the person already take this course?

When converting a lead or enrolling a student, once a course is picked:

`GET /api/leads/{lead}/enrollments/course-check/?course=<id>`

```json
{
  "course": 2,
  "suggest": "repeat",
  "enrollments": [
    {"id": 101, "status": "confirmed", "join_type": "normal",
     "batch": 5, "batch_name": "Batch 14", "current_batch": 5, "current_batch_name": "Batch 14",
     "money": {"fee": "25000.00", "paid": "12500.00", "credit": "0.00", "due": "12500.00"}}
  ]
}
```

- `suggest: "repeat"`: show "Already a student of this course. Add as Repeat", hide the fee and payment fields, and call **Add repeat** (6.2) on `enrollments[0].id`.
- `suggest: "new"`: the normal convert flow.

### 6.2 Add repeat

`POST /api/leads/{lead}/enrollments/{id}/repeat/`

```json
{"batch": 9, "shift": null, "reason": "", "started_on": null}
```

- `batch` must be another batch of the **same** course. `reason` is optional (default "Repeats Python in Batch 15.").
- Asked on a repeat seat, the repeat is made on its first enrollment.
- Returns the **new repeat enrollment** (201): `is_repeat: true`, `repeat_of`, `repeat_of_batch_name`, `agreed_amount: "0.00"`.
- Refusals: the same batch they already have ("This person already has an enrollment in Batch 14."), another course's batch ("…A repeat is in a batch of Python. To take another course, use Change course."), full or closed batch.

**In the student sheet:**
- On a repeat seat row, show the tag **Repeat** and "Fee on Batch 14". Hide Record payment, money entries and Change course on it: the server refuses them ("This is a repeat seat. Payments go on the first enrollment (Batch 14).").
- On the first enrollment, list `repeats`.
- **Remove a repeat seat:** existing `POST …/enrollments/{repeat id}/cancel/ {"reason"}`. Only the seat goes; the first enrollment and its money stay.

---

## 7. Change batch or course

### 7.1 Change batch (same course)

Use the **existing** Move: `POST /api/leads/{lead}/enrollments/{id}/move/ {"batch", "reason", "shift"?}`. **No money moves:** the fee and payments stay counted on the money batch (the batch the student first joined), and only the seat moves. This is deliberate. On the new batch's page the student shows as moved in (`moved_in: true`, `money_batch_name`): show a "Fee on Batch 14" note. Record payment still works as usual (payments belong to the enrollment) and the money counts for Batch 14. Repeat seats move the same way.

(The playground artifact moved the fee with the student. Ignore that: the backend keeps it on the first batch.)

### 7.2 Change course

**What happens.** Example: paid NPR 10,000 of a NPR 30,000 Python course, moves to MERN (NPR 30,000).

1. The Python enrollment becomes `transferred`. It leaves its seat, and its repeat seats are cancelled.
2. Its unpaid NPR 20,000 is dropped (money entry `moved_out`), so Python closes at what was paid. The NPR 10,000 payment stays on Python and keeps counting for that batch.
3. A new MERN enrollment is made and confirmed at once, **without a new payment**:
   - It gets a credit of NPR 10,000 (money entry `credit`, "Paid on earlier course").
   - It owes NPR 20,000.
   - It gets a new fee invoice.
4. If more was paid than the new fee (NPR 22,000 paid, moving to a NPR 15,000 course), the credit is NPR 15,000 and the extra NPR 7,000 stays on the old course as money owed to the student (`remaining_amount: "-7000.00"`). Refund it with the existing Refund money entry.
5. OTJ students stay OTJ (fee 0); the partner keeps paying.

**Step 1: preview (live while the user fills the dialog):**

`GET /api/leads/{lead}/enrollments/{id}/change-course-preview/?course=<id>&join_type=jrp&standard_discount=0&additional_discount=0`

```json
{
  "join_type": "normal",
  "old_fee": "25000.00",
  "paid": "12500.00",
  "listed": "30000.00",
  "standard_discount": "0",
  "additional_discount": "0",
  "net": "30000.00",
  "credit": "12500.00",
  "left_to_pay": "17500.00",
  "moved_out": "12500.00",
  "extra_on_old": "0.00"
}
```

Show it the way the artifact does:
- "NPR **12,500** paid stays on **Python**. That course closes at what was paid. The NPR 12,500 counts toward **MERN**."
- New fee **30,000**, Already paid − **12,500**, Left to pay **17,500**.
- If `extra_on_old > 0`: "NPR X more than the new fee. It stays on Python. Refund it from Payments if needed." Hide the due-date row when `left_to_pay` is 0.

Errors come back as `{"detail": "…"}`, for example "MERN has no JRP price…" or "The discounts add up to more than the listed fee…". Show them inline.

**Step 2: do it:**

`POST /api/leads/{lead}/enrollments/{id}/change-course/`

```json
{
  "course": 4,
  "batch": 12,
  "shift": null,
  "join_type": "normal",
  "standard_discount": "0",
  "additional_discount": "0",
  "due_dates": [{"due_on": "2027-01-15", "amount": "17500"}],
  "reason": "Wants MERN instead"
}
```

- `course` and `reason` are required.
- `batch` is optional: without it the student has no seat until **Join batch**.
- `join_type` is `"normal"` or `"jrp"`, and defaults to the old one. An OTJ student stays OTJ whatever is sent; a non-OTJ student can't pick OTJ.
- `due_dates` is optional. It must add up to `left_to_pay` (or to the whole new fee). Without it, the rest is due today, as with Confirm.
- Returns the **new enrollment** (201). Refresh the student sheet: the old course shows as **Transferred**, with "Changed to MERN".

**Refusals** (`{"detail": …}`):

| Case | Message |
|---|---|
| Same course | "They already take this course. To change the batch, use Move." |
| Repeat seat | "This is a repeat seat. Cancel it, or change the course on the first enrollment." |
| Not confirmed, active or completed | "Only a confirmed, active or completed enrollment can change course." |
| Already in that course | "This student already has an enrollment in MERN." |
| Batch of another course | "Batch X is a batch of another course. Pick a batch of MERN." |

**Dialog (artifact "Change batch or course", segmented control Batch / Course):**

- **Batch** mode: same-course batch select, which calls **Move** (7.1).
- **Course** mode:
  - Course select: courses the student doesn't take.
  - Batch select: batches of the picked course, optional.
  - Normal/JRP segmented control: hidden for OTJ students.
  - Listed fee (read-only) and Discount.
  - The preview summary, Due date, Reason, then Confirm.
- Repeat seats: disable the Course option.
- Where it lives: a **Change** button on each enrollment row in the student sheet, and **Change batch or course** in the ⋯ menu of batch tables.

**Money entries list** (`GET …/enrollments/{id}/adjustments/`) now also shows these kinds:
- `credit` ("Paid on earlier course") and `moved_out` ("Moved to another course").
- Both have `linked_enrollment` and `linked_course_name`.
- They can't be added by hand: the Add money entry form still offers only extra charge, discount, write-off and refund.

---

## 8. Batch page: separate tables

`GET /api/course-batches/{id}/students/` (existing) has new fields on every row of `seated`, `paused` and `moved_out`:

```json
{
  "enrollment": 140, "lead": 88, "name": "Asha Rai", "...": "existing fields",
  "join_type": "otj",
  "section": "otj",
  "is_repeat": false,
  "repeat_of": null,
  "home_enrollment": 140,
  "home_batch": 9,
  "home_batch_name": "Batch 15",
  "money": {"fee": "0.00", "paid": "0.00", "credit": "0.00", "due": "0.00"},
  "credit_from_course": null
}
```

- `section` is `"students"` (normal), `"jrp"`, `"otj"` or `"repeat"` (a repeat seat, whatever its join type).
- Build the tables from `seated` in this order: **Students**, **JRP students**, **OTJ students**, **Batch repeat**.
- `money` is the money of the enrollment that holds the fee. For a repeat row, that is the first enrollment (`home_*`); show "Paid on Batch 14" from `home_batch_name`.
- `money.fee` is the charged fee. `money.paid` is real payments, and `money.credit` is paid on an earlier course.
  - Show Paid as `paid + credit`, with the note "NPR {credit} on {credit_from_course}" when the credit is above 0.
  - Show Due as `money.due`.
- OTJ rows: show "Paid by partner" instead of money, and no Record payment button.
- Show **Record payment** only when `money.due > 0` and the row isn't OTJ. For repeat rows, it pays the `home_enrollment`.

New list `changed_course`, for the **Changed course** table:

```json
"changed_course": [
  {"enrollment": 101, "lead": 88, "name": "Pooja Adhikari", "phone": "…", "student_id": "STU-2026-0007",
   "join_type": "normal",
   "money": {"fee": "12500.00", "paid": "12500.00", "credit": "0.00", "due": "0.00"},
   "to_enrollment": 160, "to_course": "MERN Stack", "to_batch": 12, "to_batch_name": "MERN B10",
   "changed_on": "2026-12-23"}
]
```

These students left this batch through Change course. Their payments stay counted in this batch's money.

**Batch money** (`GET /api/course-batches/{id}/money/`, existing):
- `students` no longer counts repeat seats.
- `fees` and `owed` leave out OTJ (fee 0) and the credit carried in from another course, because that money was collected on the other batch.
- `collected` still includes what students who changed course had paid here.

### 8.1 Deleting a batch

`DELETE /api/course-batches/{id}/` now **works for every batch** and returns 204. It used to refuse a batch with enrollments ("…still used by money records…").

**It cannot be undone, so always show a warning first.** Get what will go from:

`GET /api/course-batches/{id}/delete-check/`

```json
{
  "batch": 9, "name": "Batch 14",
  "enrollments": 18, "students": 15, "students_kept": 3,
  "payments": 41, "invoices": 59, "money_entries": 6,
  "certificates": 12, "placements": 25, "costs": 4,
  "moved_through_kept": 2
}
```

Example warning: "Delete Batch 14? This also deletes 18 enrollments, 15 students, 41 payments, 59 invoices and receipts, and 12 certificates. 3 students who take other courses are kept. This can't be undone." Ask the user to type the batch name before enabling the Delete button.

| Goes | Stays |
|---|---|
| Every enrollment whose money is on this batch (any status), with its payments, receipts and invoices, money entries, due dates, history, seat history, certificates, Teams licences and reminder logs | Leads (a lead left with nothing becomes a plain lead again) |
| Repeat seats of those enrollments, in any batch | Students who still have another enrollment |
| Students left with no enrollment | Students whose money is on another batch and who only moved through, sit in or paused out of this batch: only their seat here and their seat history here go |
| The batch's costs, close records, certificates and shifts | The newer enrollment after Change course: its link to the deleted one is cleared, its credit stays |

Permission: the same as before (`course.delete_coursebatch`, staff have it).

### 8.2 Deleting a student, a payment or a certificate

These three deletes are permanent and can't be undone. Each one:

- returns `204` with no body on success;
- refuses with `400 {"detail": "message"}` (show the message as it is);
- returns `403` without the right, and `404` for a record outside the workspace.

| What | Call | Permission |
|---|---|---|
| Student, preview | `GET /api/students/{id}/delete-check/` | `student.view_student` |
| Student | `DELETE /api/students/{id}/` | `student.delete_student` |
| Payment | `DELETE /api/leads/{lead}/enrollments/{enrollment}/payments/{id}/` | `lead.delete_payment` |
| Certificate | `DELETE /api/certificates/{id}/` | `course.delete_certificate` |

Staff have all three rights. The role screen (`GET /api/permissions/`) lists all three, so admins can give them to roles. `course.delete_certificate` is new on that screen.

#### Student

`DELETE /api/students/{id}/` used to refuse a student with enrollments or payments. It now deletes the student and everything of theirs in one go: it all goes, or nothing does.

Show a warning built from the preview first:

`GET /api/students/{id}/delete-check/`

```json
{
  "student": 31, "name": "Sita Sharma",
  "enrollments": 2, "payments": 5, "invoices": 7,
  "money_entries": 1, "certificates": 1, "placements": 3,
  "documents": 2
}
```

- `invoices` counts invoices and receipts together.
- `money_entries` counts discounts, extra charges, write-offs, refunds and course-change credits.
- `placements` counts seat history rows.

Example warning: "Delete Sita Sharma? This also deletes 2 enrollments, 5 payments, 7 invoices and receipts, 1 certificate and 2 documents. This can't be undone." Ask the user to type the student's name before enabling Delete.

| Goes | Stays |
|---|---|
| The student and their documents and branch moves | The lead. It becomes a plain lead again (not converted), so it shows in Leads |
| Every enrollment of theirs (any status), including repeat seats in other batches | Emails already sent: their log rows stay, without the link |
| Their payments, online payments, receipts, invoices, money entries, due dates, payment plans, enrollment history, seat history, certificates, Teams licences and reminder logs | Follow-ups: they stay on the lead, without the link to the enrollment |
| Links from other enrollments: a Change course link (`changed_from`), a repeat link (`repeat_of`) and the linked enrollment on a credit are cleared | |

After a delete, go back to the students list and refresh the lead if it's open.

#### Payment

`DELETE /api/leads/{lead}/enrollments/{enrollment}/payments/{id}/`

A reason is **required**. Send it in the body, or as a query value when your HTTP client can't send a body with DELETE:

```json
{"reason": "Entered twice by mistake"}
```

or `DELETE …/payments/{id}/?reason=Entered%20twice%20by%20mistake`.

With no reason (or only spaces), the call refuses with `400 {"detail": "Give a reason."}`.

What happens:

- The payment goes, with its receipt (the payment's invoice row) and its online payment record, if any. Emails that sent the receipt keep their log row, without the link.
- Paid and left to pay are counted from the payments, so the next `GET` of the enrollment already shows the new figures. Refetch the enrollment and the payments list after the delete.
- The enrollment's history gets a **"Payment deleted"** row. It shows in the lead's history under the money kind.
  - `action`: `"delete_payment"`.
  - `action_display`: `"Payment deleted"`.
  - `reason`: `"Payment of NPR 10,000 deleted. Entered twice by mistake"`.
  - `before`: `{amount, status, date, account, reference, receipts, balance}`. `receipts` is a list of the deleted receipt numbers; `balance` is what was left to pay before.
  - `after`: `{amount, balance}`, with the balance after the delete.

Use a confirm dialog with a required reason field: "Delete this payment of NPR 10,000? Its receipt goes too. The amount is added back to what's left to pay."

#### Certificate

`DELETE /api/certificates/{id}/`

- The certificate goes. Its number no longer verifies on the public check page.
- Emails that sent it keep their log row, without the link.
- There is no stored PDF to remove: the PDF is drawn when it is opened.
- A new certificate can be issued for the enrollment afterwards, in the usual way.

Confirm first: "Delete certificate SS-2026-0012 for Sita Sharma? Its number will stop verifying."

---

## 9. Dashboard revenue: with or without OTJ

`GET /api/reports/revenue/?start_date=&end_date=` (existing) has new fields:

```json
{
  "summary": {
    "total_collected": "411000.00",
    "otj_collected": "152500.00",
    "total_collected_with_otj": "563500.00",
    "outstanding_to_collect": "98000.00",
    "otj_outstanding": "75000.00",
    "successful_payments": 41
  },
  "by_payment_method": [ "...as before..." ],
  "by_month": [
    {"month": "2026-11", "collected": "200000.00", "otj_collected": "60000.00", "total_with_otj": "260000.00"},
    {"month": "2026-12", "collected": "211000.00", "otj_collected": "92500.00", "total_with_otj": "303500.00"}
  ]
}
```

- `total_collected` is unchanged (student payments less refunds) and is the **Without OTJ** figure.
- The **With OTJ** figure is `total_collected_with_otj`.
- Remember the toggle per user on the frontend (the artifact keeps it in local storage).
- `by_month` gives the monthly stacked bars: `collected` plus `otj_collected`.
- `otj_outstanding` is what partners still owe now; it ignores the date range.
- `otj_collected` uses the payment date and leaves out voided payments.

**Agent reports:** repeat seats and enrollments made by Change course aren't counted as new sales. The sale stays the first course's.

---

## 10. Screen checklist (maps to the artifact)

- [ ] **Courses:** JRP price field and column (`jrp_amount`).
- [ ] **Leads list:**
  - [ ] Joins-as chips (`?join_type=`).
  - [ ] Partner and OTJ batch under the phone for OTJ leads (`otj[0]`).
  - [ ] Partner filter (`?otj_partner=`).
- [ ] **Lead form and sheet:** "Joins as" select (`join_type`).
- [ ] **Convert to student:**
  - [ ] "Joins as" segmented control, with the fee following it.
  - [ ] JRP with no price disables Confirm.
  - [ ] OTJ hides the payment fields and shows the partner.
  - [ ] Course check calls `course-check` and switches to "Add as Repeat" when `suggest == "repeat"`.
- [ ] **Student sheet:**
  - [ ] Join type badge; Repeat tag.
  - [ ] "Changed to X" / "NPR X paid on Python" notes.
  - [ ] Change button (batch → Move, course → change-course with preview).
  - [ ] Repeat button (pick a batch of the same course).
  - [ ] No payment actions on repeat or OTJ rows.
- [ ] **Batch page:**
  - [ ] Students / JRP / OTJ / Repeat tables, then Changed course.
  - [ ] Money from `money` with credit notes.
- [ ] **OTJ:**
  - [ ] Partners list and sheet (CRUD, switch off).
  - [ ] Partner page (its batches, totals).
  - [ ] OTJ batch page: members table with fee, paid, due and course (plus batch, or "No batch yet"); Add one; Add many (paste); Edit fee; Remove; Assign (course, batch optional, or Not assigned).
  - [ ] Row checkboxes and tick all, with a bulk bar: Assign course, Not assigned, Remove, Record payment (5.4.1). Show the skipped names.
  - [ ] Status select with **Completed**; show `completed_at` and "On Ledger" for completed OTJ batches.
- [ ] **Ledger page:** OTJ rows (`ledger_source == "otj"`) with partner and OTJ batch, a Student badge, `ledger_date` in the Date column, and the chips All / From sheet / OTJ completed (`?ledger_source=`). Counts from `ledger-options` (`total`, `sheet`, `otj_completed`).
  - [ ] Record payment (one or many, Pay all due); payments list with Void.
- [ ] **Dashboard:** revenue With/Without OTJ toggle; monthly bars from `by_month`.
- [ ] **Delete batch:** warning built from `delete-check`, type the name to confirm, then `DELETE`.
- [ ] **Delete student:** warning built from `GET /api/students/{id}/delete-check/`, type the name to confirm, then `DELETE`; show the button only with `student.delete_student`.
- [ ] **Delete payment:** confirm dialog with a required reason, `DELETE` with `{"reason"}`, then refetch the enrollment and its payments; show the button only with `lead.delete_payment`.
- [ ] **Delete certificate:** confirm, then `DELETE /api/certificates/{id}/`; show the button only with `course.delete_certificate`.

---

## 11. Notes and limits

- **Teams licence on Change course:** the old enrollment's Teams licence stays with it and shows "Action required", the same as when an enrollment is cancelled or transferred today. Free or reassign it from the Teams screen.
- **Reclaim:** to bring back a cancelled enrollment with money on it, use the existing **Reinstate**. There is no separate "reclaim" action.
- **Leads page tabs** (New, Responded, Follow-ups, Dead…) already exist in the backend and are unchanged. The artifact's leads page was only a playground of those.
- **Migrations:** `course 0025`, `lead 0078`, `lead 0079`, `otj 0001`, `otj 0002`, `otj 0003`. They only add columns, tables and choices (the "Payment deleted" history choice, the OTJ batch's Completed status with `completed_at`, and the renamed OTJ history labels). Existing rows get `join_type = "normal"` and `jrp_amount = null`.
