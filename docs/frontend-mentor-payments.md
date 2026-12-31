# Frontend guide: mentor payments in every workspace (requirement 11)

Backend branch: `feat/requirements-unblocked`. Reference: the client's "Mentor Payment Update" sheet (one tab per month).

Until now, mentors and what they cost existed only for B2B trainings (the `/mentors` page in the B2B menu). Now **every workspace** (B2C, Master class, and any new one such as "Technical") has mentors, and each **course batch** records what its mentors are paid. The client's sheet has two kinds of mentor:

| Kind | Who | How they are paid | Status |
|---|---|---|---|
| **External** | An outside mentor (`in_house: false`) | A **rate per session**. Paid in parts: the **1st payment after 20 days**, the **2nd after 40**, the **3rd after 60**, each part = sessions × rate. | **To pay**, then **Paid** |
| **Internal** | A team member (`in_house: true`) | Not paid per session (they're on salary). Their **sessions are counted** at their own rate or, without one, the **average rate per session of the external mentors**, so the batch shows what it really cost. | always **Counted** |

**Batch profit:** every mentor payment (To pay, Paid and Counted) is a cost of its batch. The batch's `costs` and `profit` already include it everywhere: the batch money panel, Batch profit, and the figures kept when a batch closes.

Nothing changes for B2B trainings: their mentor costs (`/api/mentor-costs/`) stay as they are.

---

## 1. Navigation

- Show **Mentors** in the menu of **every workspace**, not only B2B. Mentors are per workspace: the list shows the open workspace's mentors.
- The Mentors page gets two tabs:
  1. **Mentors**: the people (§2).
  2. **Payments**: the month view, like the client's sheet (§4).
- On the batch page's money panel, add a **Mentor payments** block (§5).

Rights (§7): the Mentors tab needs `lead.view_mentor`; the Payments tab and the batch block need `lead.view_mentorpayment`.

---

## 2. Mentors (`/api/mentors/`)

Same endpoint as before, now used in every workspace. New and changed fields:

| Field | Type | Notes |
|---|---|---|
| `in_house` | bool | **Internal** when true, **External** when false. Show it as a "Kind" select: External / Internal. |
| `kind` | `"external"` \| `"internal"` | Read-only, the same as `in_house` in words. |
| `rate_per_session` | money string or `null` | **New.** "Rate per session (Rs)". For an external mentor this is what a session is paid. For an internal mentor, leave it blank to use the external average. Can't be below 0. |
| `hourly_rate` | money or `null` | B2B only (in-house hours on trainings). Show it only in the B2B workspace. |
| `courses` | text | What they teach, as typed ("CS", "BDA/DSML"). The sheet's "Course" column. |
| `batch_payments_count` | int | **New**, read-only. How many course batch payments they have. |
| `batch_paid_total` | money string | **New**, read-only. Paid to them for course batches. |
| `batch_to_pay_total` | money string | **New**, read-only. Still to pay them for course batches. |
| `batch_counted_total` | money string | **New**, read-only. Their internal sessions, counted. |
| `costs_count`, `paid_total`, `to_pay_total` | | Unchanged: **B2B training** costs only. |

Suggested list columns: Name, Kind, Courses, Rate per session, Payments (`batch_payments_count`), Paid, To pay (or "Counted" for internal), Active.

Filters that already exist: `?in_house=true|false`, `?is_active=true|false`, `?search=`.

**Delete:** a mentor with any payment (B2B or batch) can't be deleted:
`400 {"detail": "This mentor has 2 payments. Switch them off instead."}`. Offer "Switch off" (`PATCH {"is_active": false}`). A switched-off mentor can't be picked for new payments.

---

## 3. Mentor payments (`/api/mentor-payments/`)

### 3.1 A payment

```json
{
  "id": 12,
  "course_batch": 40, "course_batch_name": "CS Batch 7", "course": 5, "course_name": "Cyber Security",
  "batch_start_date": "2026-12-01",
  "mentor": 3, "mentor_name": "External One", "internal": false,
  "part": 1, "part_display": "1st payment",
  "sessions": "20.00", "rate": "1386.00", "amount": "27720.00",
  "due_on": "2026-12-21",
  "status": "to_pay", "status_display": "To pay",
  "paid_on": null,
  "note": "",
  "created_by_name": "Admin", "created_at": "…", "updated_at": "…"
}
```

- `status`: `to_pay` ("To pay"), `paid` ("Paid"), `counted` ("Counted (internal)").
- `internal`: copied from the mentor when the payment is added. Read-only.
- `part`: 1, 2, 3… (up to 12), or `null` for a one-off payment. Show `part_display`.
- Money fields are strings with 2 decimals. `sessions` may have halves ("6.50").

### 3.2 Add: `POST /api/mentor-payments/`

| Field | Required | Notes |
|---|---|---|
| `course_batch` | yes | A batch of the open workspace. Can't change later. |
| `mentor` | yes | An **active** mentor of the **same workspace** as the batch. Can't change later. |
| `part` | no | 1st / 2nd / 3rd payment. A mentor has each part **once** per batch. |
| `sessions` | no* | Sessions taught in this part. |
| `rate` | no | Left out: the mentor's `rate_per_session`. For an internal mentor without a rate: the average rate of the workspace's active external mentors. |
| `amount` | no* | Left out: **sessions × rate**. Send it to type a different amount (the sheet has odd amounts like 10437). |
| `due_on` | no | Left out, for a `part`: the batch's start date + **20 days × part** (1st: +20, 2nd: +40, 3rd: +60). For an internal mentor, use it as "the month of these sessions". |
| `status` | no | External: `to_pay` (default) or `paid`. Internal: always `counted` (the default). |
| `paid_on` | no | Only with `paid`. Left out when paid: today. |
| `note` | no | Free text. |

\* Give `amount`, or both `sessions` and a rate (sent, or the mentor's, or the average).

**The form:**

1. Mentor (searchable select of active mentors; show the Kind and rate next to each name).
2. Part (1st / 2nd / 3rd / One-off). Prefill the next part the mentor doesn't have on this batch yet.
3. Sessions. Rate per session (prefilled from the mentor; for an internal mentor with no rate, prefill `average_rate` from `/summary/`, §4).
4. Amount: show "= sessions × rate" live, with a pencil to type another amount.
5. Due on (prefilled from the batch start + 20 × part).
6. For an external mentor, a "Paid already" switch with a date.

**Errors** (`400`, field → messages):

| Field | Message |
|---|---|
| `mentor` | "This mentor is in another workspace than the batch." / "External One is switched off." |
| `part` | "External One already has a 1st payment for this batch." / "Pick a part from 1 to 12." |
| `amount` | "Give the amount, or the sessions and the rate per session." |
| `status` | "An internal mentor isn't paid per session: their sessions are only counted." / "Only an internal mentor’s sessions are counted. Pick To pay or Paid." |
| `paid_on` | "Only a paid payment has a paid date." |
| `sessions` / `rate` / `amount` | "… can't be below 0." |

### 3.3 Edit: `PATCH /api/mentor-payments/{id}/`

- Any field but `course_batch` and `mentor` (those give `400 "This can't be changed. Delete the payment and add a new one."`).
- Changing `sessions` or `rate` without sending `amount` works the amount out again. To keep a typed amount, send it too.
- `{"status": "paid"}` sets `paid_on` to today unless you send one. `{"status": "to_pay"}` clears `paid_on`.

### 3.4 Delete: `DELETE /api/mentor-payments/{id}/`

- `204`. A **paid** payment can't be deleted: `400 {"detail": "This payment is marked paid. Mark it To pay first if that was a mistake."}`.

### 3.5 Mark several paid: `POST /api/mentor-payments/mark-paid/`

```
{ "ids": [12, 13, 20], "paid_on": "2026-12-22" }      // paid_on optional: today

200 { "marked": 2, "paid_on": "2026-12-22",
      "skipped": [ { "id": 20, "reason": "An internal mentor’s sessions are only counted." } ] }
```

- At most 200 ids. Skipped reasons: "Not found.", "Already paid.", "An internal mentor’s sessions are only counted."
- Use it for a "Mark paid" button on ticked rows of the Payments tab. Show the skipped ones in a toast.

### 3.6 List and filters: `GET /api/mentor-payments/`

Paged (`page`, `page_size` up to 100). Newest first.

| Filter | Example | Notes |
|---|---|---|
| `month` | `2026-12` | On the payment's date: **paid on**, else **due on**, else the day it was added. |
| `date__gte`, `date__lte` | `2026-12-01` | The same date. |
| `course_batch` | `40` | One batch. |
| `course` | `5` | Every batch of a course. |
| `mentor` | `3` | |
| `status` | `to_pay` / `paid` / `counted` | |
| `internal` | `true` / `false` | External or internal tab. |
| `part` | `1` | |
| `search` | `cyber` | Mentor name, batch name, course name, note. |
| `ordering` | `due_on`, `-paid_on`, `amount`, `part`, `on_date`, `created_at` | |

---

## 4. Payments tab (the month view): `GET /api/mentor-payments/summary/`

The sheet has one tab per month, with external mentors on top and internal mentors below. Build that as:

- A **month picker** (default: this month) → `?month=YYYY-MM` on both the list and the summary.
- **Tiles** from `totals`: Paid this month, To pay, Internal (counted), Sessions, and "Average rate per session" (`average_rate`).
- **External mentors** table (`?internal=false`). Columns as on the sheet: Mentor, Course / Batch, Rate per session, Part, Sessions, Amount, Due on, Paid on, Status. Tick boxes → **Mark paid** (§3.5).
- **Internal mentors** table (`?internal=true`). Columns: Mentor, Course / Batch, Sessions, Rate, Amount (counted).
- Rows per mentor with totals: use `by_mentor`.

Same filters as the list (§3.6). The reply:

```json
{
  "average_rate": "1300.00",
  "totals": {
    "payments": 3, "sessions": "40", "amount": "43000.00",
    "paid": "20000.00", "to_pay": "10000.00", "counted": "13000.00"
  },
  "by_mentor": [
    { "mentor": 3, "mentor_name": "External One", "internal": false, "rate_per_session": "1000.00",
      "batches": 1, "payments": 2, "sessions": "30", "amount": "30000.00",
      "paid": "20000.00", "to_pay": "10000.00", "counted": "0.00" },
    { "mentor": 7, "mentor_name": "Internal One", "internal": true, "rate_per_session": null,
      "batches": 1, "payments": 1, "sessions": "10", "amount": "13000.00",
      "paid": "0.00", "to_pay": "0.00", "counted": "13000.00" }
  ]
}
```

- `by_mentor`: external mentors first (biggest amount first), then internal.
- `average_rate`: the average `rate_per_session` of the open workspace's **active external** mentors (`null` when none has a rate). This is the sheet's "Average Amount per session"; internal sessions without a rate are counted at it.
- `sessions` is a plain number string ("30", "6.5").

---

## 5. Batch page: money panel

`GET /api/course-batches/{id}/money/` (needs `course.view_batchcost`, as before) gains:

```json
{
  "figures": { "students": 12, "fees": "…", "collected": "…", "owed": "…", "costs": "49500.00", "profit": "…" },
  "cost_split": { "batch_costs": "5000.00", "mentor_payments": "44500.00" },
  "mentor_totals": { "paid": "20000.00", "to_pay": "10000.00", "counted": "14500.00", "total": "44500.00" },
  "mentor_payments": [ { …payment as in §3.1… } ],
  "costs": [ …the batch's own costs, as before… ],
  …
}
```

- **`figures.costs` now = the batch's costs + its mentor payments**, so `profit` already counts the mentors. Don't add them again.
- Under the costs list, show the **Mentor payments** block: the rows of `mentor_payments` (Mentor, Part, Sessions × Rate, Amount, Due on, Status), the `mentor_totals` line (Paid · To pay · Counted), and buttons:
  - **Add mentor payment** (§3.2 with `course_batch` set; needs `lead.add_mentorpayment`),
  - per row: **Mark paid** / **Edit** / **Delete** (`change_` / `delete_mentorpayment`).
  After each change, fetch `money/` again so the figures update.
- Show the split under the Costs figure: "Costs 49,500 (batch 5,000 + mentors 44,500)".
- **Trainer costs:** the batch's own cost kind "Trainer" still exists and still counts. To avoid counting a mentor twice, record mentors **only** as mentor payments from now on. A hint on the Add cost dialog when "Trainer" is picked helps: "Mentors are paid under Mentor payments."
- **Closed batch:** a mentor payment added after the close shows in `after_close.costs`, like any later cost.

---

## 6. Batch profit page and batch delete

- `GET /api/reports/batch-profit/`: each row of `results` gains **`mentor_costs`** (the part of `costs` that is mentor payments), and `summary` gains `mentor_costs`. Show it as a column or in the cost tooltip. `costs`, `profit` and `margin` already include it.
- `GET /api/course-batches/{id}/delete-check/` gains **`mentor_payments`** (a count). Add it to the delete warning: "3 mentor payments". Deleting the batch removes them.

---

## 7. Rights (Settings › Roles)

The Roles screen (`/api/permissions/grouped/`) has a new section **Mentors**: "Mentors" (moved out of B2B) and **"Mentor payments (batches)"**.

| Right | What it allows |
|---|---|
| `lead.view_mentor` | See mentors (unchanged). |
| `lead.add_mentor` / `change_mentor` / `delete_mentor` | Add, edit, delete mentors (unchanged). |
| `lead.view_mentorpayment` | See mentor payments: list, summary, Payments tab. |
| `lead.add_mentorpayment` | Add a mentor payment. |
| `lead.change_mentorpayment` | Edit a payment, and **Mark paid**. |
| `lead.delete_mentorpayment` | Delete a payment that isn't paid. |

Staff can do everything. Hide or disable the buttons without the right; the server answers `403` anyway. The batch money panel itself still needs `course.view_batchcost`.

---

## 8. Checklist

- [ ] Mentors in every workspace's menu; Kind (External / Internal) and Rate per session on the mentor form; batch totals in the list.
- [ ] Payments tab: month picker, tiles, External and Internal tables, tick + Mark paid, `skipped` toast.
- [ ] Add / edit payment dialog with the defaults: next part, rate, sessions × rate, due date (start + 20 × part).
- [ ] Batch money panel: Mentor payments block, totals, cost split; refresh `money/` after changes.
- [ ] Batch profit: `mentor_costs` column; delete warning count.
- [ ] Buttons follow the rights in §7.
