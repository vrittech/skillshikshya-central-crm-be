# Frontend guide: Refunds section (requirement 22)

Backend branch: `feat/requirements-unblocked`. Every address below starts with `/api/`, and is sent with the usual `X-Workspace` header: cases belong to the workspace of the enrollment's course.

## 0. In one minute

A new **Refunds** section in the sidebar.

1. Someone with the right **opens a case**:
   - They search and pick the student. The picker shows course, batch, money and the parent's number.
   - They enter the **amount asked for**, a **reason** and optional **files** (several), and pick the **counselor** the case is given to (`assigned_to`).
2. The counselor **calls** the student, or a **parent** whose number the student gave, and logs each call on the case. Refund calls are saved as lead calls, so they also show in the lead's call log and use call minutes like any call.
3. Someone with the right **decides**:
   - **Approve**, with a reason and the **amount refunded**, which can differ from the amount asked. A refund entry is added to the enrollment's money, so paid, left to pay and batch profit follow. The case can also **cancel the enrollment** at the same time.
   - **Reject**, with a reason. Nothing is refunded.
4. Approved students show in the batch's new **Refund** table, next to JRP, OTJ and repeat.
5. A **refund report**: cases per month, approved or rejected, by counselor, batch and course, plus CSV export.

Case statuses: `open` → `approved` or `rejected`. A decided case can't be changed. Only **one open case per enrollment** at a time; after a rejection, a new case can be opened.

---

## 1. Rights (Settings › Roles, section "Refunds")

| Right | Label | What it allows in the UI |
|---|---|---|
| `lead.view_refundcase` | See all | The Refunds page with **every** case, and the **Report** tab. Without it, the Refunds page shows only cases **given to me** or **opened by me**. |
| `lead.add_refundcase` | Open a case | "New refund case" button and the student picker. |
| `lead.change_refundcase` | Edit | Edit an open case (amount asked, reason, parent's number, who it's given to), add or remove files, and log calls on **any** open case. |
| `lead.delete_refundcase` | Delete | Delete a case that wasn't approved. |
| `lead.decide_refundcase` | Approve or reject | Approve and Reject buttons. |

- **The person a case is given to** always sees that case, logs calls on it and adds or removes files, **without any refund right**.
- **Sidebar item "Refunds"**: show it to anyone with any refund right. Also show it to anyone who has cases given to them, for example as "My refund cases". A simple rule is to show it for any signed-in user whose `GET refund-cases/?mine=true&page_size=1` count is greater than 0, or who has a refund right.
- On deploy, the **Administrator** role gets every refund right. Other roles get them in Settings › Roles.
- Don't compute rights from rows yourself. Each case carries `can_edit`, `can_decide`, `can_work` and `can_delete` for the signed-in user (see §3).

---

## 2. Opening a case

### 2.1 Pick the student: `GET refund-cases/students/?search=<text>`

- Needs `lead.add_refundcase`.
- Search by name, phone, email, student ID or lead number, at least 2 characters (fewer returns `{"results": []}`).
- Returns up to 20 **enrollments**, newest first. A student with two courses shows twice, so the user picks the course.
- Pending enrollments aren't listed.

```json
{ "results": [{
  "enrollment": 41, "lead": 88, "student": 30, "student_code": "STU-2026-0012",
  "name": "Sita Rai", "phone": "9800000001", "email": "sita@example.com",
  "guardian_name": "Hari Rai", "guardian_phone": "9800000002", "guardian_relation": "Father",
  "course": 3, "course_name": "Python", "batch": 12, "batch_name": "Python B4",
  "enrollment_status": "active", "enrollment_date": "2026-11-02", "join_type": "normal",
  "counselor": 7, "counselor_name": "Ram",
  "money": { "agreed": "30000.00", "paid": "10000.00", "refunded": "0", "refundable": "10000.00", "left": "20000.00" },
  "open_case": null,
  "can_open": true, "why_not": null
}]}
```

- **Show in each result:** name, student ID, phone, course, batch, enrollment status, counselor, and paid / refundable.
- **When `can_open` is false:** grey the row out and show `why_not`:
  - "This enrollment already has an open refund case (RF-2027-00004)." Link to `open_case.id`.
  - "Nothing was paid on this enrollment that wasn’t refunded, so there is nothing to refund."
  - "This is a repeat seat: its money is on the first enrollment. Open the case there."
- `guardian_*` falls back to the lead's second phone when the student has no guardian number. Use it to prefill the parent fields.

### 2.2 Files

Upload each file first with the existing `POST /api/upload/` (`upload.service.ts`). Then send the address it returns.

### 2.3 Create: `POST refund-cases/`

```json
{
  "enrollment": 41,
  "requested_amount": "8000",
  "reason": "Moving abroad next month",
  "assigned_to": 7,
  "parent_name": "Hari Rai", "parent_phone": "9800000002", "parent_relation": "Father",
  "files": [ { "file": "/api/files/ab12…", "name": "Refund form" }, { "file": "/api/files/cd34…", "name": "Bank details" } ]
}
```

| Field | Required | Notes |
|---|---|---|
| `enrollment` | yes | From the picker. |
| `requested_amount` | yes | More than 0, and no more than `money.refundable`. |
| `reason` | yes | |
| `assigned_to` | no | A user who works in this workspace. Use the same user picker as for lead counselors. Can be set later with Edit. |
| `parent_name`, `parent_phone`, `parent_relation` | no | **Leave them out** to take the student's guardian. **Send `""`** to keep them empty. |
| `files` | no | A list of `{file, name}`. `name` is optional. |

**Reply:** `201` with the case (§3). The counselor gets a notification: "**Refund case given to you**".

**Errors (400):**

| Field | Message |
|---|---|
| `enrollment` | one of the `why_not` texts above |
| `requested_amount` | "The amount must be more than 0." / "Only NPR 10,000 can be refunded: what was paid and not refunded yet." |
| `reason` | "Say why the student wants a refund." |
| `assigned_to` | "Pick an active user who works in this workspace." |
| `files[i].file` | "Enter the address the upload gave, or a web address starting with https://." |

A `403` ("You can’t open refund cases.") means the user lacks the right.

---

## 3. The case

`GET refund-cases/{id}/`. List rows have the same shape.

```json
{
  "id": 5, "reference": "RF-2027-00005", "status": "open", "status_display": "Open",
  "enrollment": 41, "lead": 88, "student": 30, "student_code": "STU-2026-0012",
  "name": "Sita Rai", "phone": "9800000001", "email": "sita@example.com",
  "course": 3, "course_name": "Python",
  "batch": 12, "batch_name": "Python B4",
  "current_batch": 12, "current_batch_name": "Python B4",
  "enrollment_status": "active", "enrollment_date": "2026-11-02", "counselor_name": "Ram",
  "money": { "agreed": "30000.00", "paid": "10000.00", "refunded": "0", "refundable": "10000.00", "left": "20000.00" },
  "requested_amount": "8000.00", "reason": "Moving abroad next month",
  "parent_name": "Hari Rai", "parent_phone": "9800000002", "parent_relation": "Father",
  "assigned_to": 7, "assigned_to_name": "Ram",
  "approved_amount": null, "decision_reason": "", "decided_by": null, "decided_by_name": null, "decided_at": null,
  "adjustment": null,
  "files": [ { "id": 1, "name": "Refund form", "file": "/api/files/ab12…", "uploaded_by": 2, "uploaded_by_name": "Admin", "uploaded_at": "…" } ],
  "calls_count": 2, "last_call_at": "2027-01-01T10:15:00+05:45",
  "history": [
    { "at": "…", "by": 2, "by_name": "Admin", "what": "opened", "detail": "NPR 8,000 asked, given to Ram" },
    { "at": "…", "by": 2, "by_name": "Admin", "what": "edited", "detail": "given to Ram → Sita" }
  ],
  "created_by": 2, "created_by_name": "Admin", "created_at": "…", "updated_at": "…",
  "can_edit": true, "can_decide": true, "can_work": true, "can_delete": true
}
```

- **Batches:** `batch` is the batch the student sat in when the case was opened. It's used for the batch's Refund table and the report by batch. `current_batch` is where they sit now.
- **Money** is live: `money.refunded` includes this case's refund once approved.
- **`history`** records what happened, oldest first. `what` is `opened`, `edited`, `approved` or `rejected`. Show it as a small timeline.
- **`adjustment`** is the id of the refund money entry an approval added, which shows in the enrollment's money entries.
- **Buttons, all for the signed-in user:**
  - `can_edit`: Edit.
  - `can_decide`: Approve / Reject.
  - `can_work`: Log call / Add file / remove file.
  - `can_delete`: Delete.

All of them are false once the case is decided, except `can_delete` on a rejected case.

---

## 4. The Refunds page

### 4.1 List: `GET refund-cases/`

Paged like other lists (`page`, `page_size`).

| Query | |
|---|---|
| `status` | `open`, `approved`, `rejected` |
| `mine=true` | cases given to me |
| `assigned_to`, `batch`, `course`, `enrollment`, `lead` | ids |
| `opened_from`, `opened_to` | `YYYY-MM-DD`, the date the case was opened |
| `search` | reference, student name, phone, student ID, parent's number |
| `ordering` | `created_at`, `decided_at`, `requested_amount`, `approved_amount` (prefix `-` for descending). Default: newest first. |

**Suggested layout:**
- Tabs **Open / Approved / Rejected / All**, plus **My cases** (`mine=true`).
- Columns: reference, student (name, student ID, phone), course and batch, asked, given to, calls (`calls_count`, `last_call_at`), status, refunded, opened.
- Buttons: **New refund case** (`lead.add_refundcase`), **Export** (`lead.view_refundcase`), **Report** tab (`lead.view_refundcase`).

### 4.2 Export: `GET refund-cases/export/`

- Takes the same filters as the list and returns a CSV.
- Columns: Reference, Opened, Student, Student ID, Phone, Course, Batch, Asked, Reason, Given to, Calls, Status, Refunded, Decision reason, Decided by, Decided on.
- Needs `lead.view_refundcase`.

### 4.3 Case page `/refunds/{id}`

Notifications link here.

- **Header:** reference, status badge, student (link to the lead `/leads/{lead}`), course, batch, enrollment status, counselor.
- **Money card:** paid, refunded, refundable, left. Asked, then refunded once approved.
- **Details:** reason, parent (name, relation, phone), given to, files (open or download), history.
- **Calls** (§5), with **Log call** when `can_work`.
- **Actions:** Edit (`can_edit`), Approve / Reject (`can_decide`), Delete (`can_delete`).

---

## 5. Calls

### 5.1 List: `GET refund-cases/{id}/calls/`

Newest first, not paged:

```json
[{
  "id": 901, "lead": 88, "refund_case": 5, "contact": "parent", "phone_number": "9800000002",
  "call_timestamp": "…", "direction": "outbound", "duration_seconds": 150, "duration_formatted": "2m 30s",
  "outcome": "Father agrees to a refund", "notes": "Call back after 5pm", "recording_url": null,
  "caller": "Ram", "created_by": 7, "created_by_name": "Ram", "created_at": "…"
}]
```

### 5.2 Log a call: `POST refund-cases/{id}/calls/`

Allowed for the person the case is given to, or `lead.change_refundcase`. The case must be open.

| Field | Required | Notes |
|---|---|---|
| `contact` | no | `student` (default), `parent` or `other`: who was called. |
| `phone_number` | no | Left empty, the server uses the student's phone for `student` and the case's `parent_phone` for `parent`. For `other`, type it. |
| `call_timestamp` | no | Defaults to now. |
| `direction` | no | `outbound` (default), `inbound`, `whatsapp` |
| `duration_seconds` or `duration_input` | no | `duration_input` takes "2:30" or "2m 30s", as on lead calls. |
| `outcome` | no | Short text, for example "Agrees to stay", "Wants full refund" or "Not reachable". |
| `notes` | no | |
| `recording_url` | no | |

**Dialog:**
- A "Who did you call?" toggle: **Student** / **Parent** / **Other**, showing the number that will be used.
- Disable **Parent** when the case has no `parent_phone`; offer to add it with Edit.

**Reply:** `201` with the call. Refresh the case (`calls_count`, `last_call_at`).

**Errors:**
- 400 `phone_number`: "Add the parent’s number to the case, or type the number called."
- 400 `duration_input`: the usual duration message.
- 400 `detail`: "Insufficient call minutes (required … seconds, available … seconds)." WhatsApp calls use no minutes.
- 400: "This case was already approved." (or rejected).
- 403: "Only the person the case is given to, or someone who can edit cases, logs calls."

These calls are **lead calls**. They also appear in the lead's Calls tab (`GET leads/{lead}/calls/`), where each call now has `refund_case` (id or null) and `contact`. They are in the global Calls page too, without those two fields. On the lead's calls, show a small "Refund RF-…" chip when `refund_case` is set, linking to `/refunds/{refund_case}`. They don't change the lead's status and don't run automations.

---

## 6. Files

| Action | Call | Who |
|---|---|---|
| Add | `POST refund-cases/{id}/files/` `{ "file": "/api/files/…", "name": "Bank details" }` → 201 with the file | `can_work`, case open |
| Remove | `DELETE refund-cases/{id}/files/{file_id}/` → 204 | `can_work`, case open |

Upload with `POST /api/upload/` first, as in §2.2.

---

## 7. Edit: `PATCH refund-cases/{id}/`

- Needs `lead.change_refundcase`, and the case must be open.
- Send only the fields that change: `requested_amount`, `reason`, `assigned_to` (id or `null`), `parent_name`, `parent_phone`, `parent_relation`.
- The errors are the same as at create, plus "This case was already approved." (or rejected).
- Changing `assigned_to` notifies the new person.
- Each edit adds an `edited` row to `history`.

---

## 8. Decide

### Approve: `POST refund-cases/{id}/approve/`

```json
{ "approved_amount": "6000", "reason": "Agreed on 6000 after the call with the father", "cancel_enrollment": false }
```

| Field | Required | Notes |
|---|---|---|
| `approved_amount` | yes | More than 0, and no more than `money.refundable`. It may differ from `requested_amount`. |
| `reason` | yes | |
| `cancel_enrollment` | no | `true` also cancels the enrollment: the student leaves the batch and their seat is freed. It's noted in the enrollment history. Default `false`: the student stays enrolled. |

**What happens:**
- A **refund** money entry of `approved_amount` is added to the enrollment, with reason `Refund case RF-…: <reason>`. It shows in the enrollment's money entries and history.
- Paid, left to pay, the student's dues and batch profit follow, because refunds already count there.
- The person the case is given to and the person who opened it get "**Refund case approved**".

**Dialog:**
- Prefill the amount with `requested_amount`, and show "Refundable: NPR {money.refundable}".
- Add a checkbox "Also cancel the enrollment (the student leaves the batch)".

**Errors (400):**
- `approved_amount`: "The amount must be more than 0." / "Only NPR … can be refunded: what was paid and not refunded yet."
- `reason`: "Say why the refund is approved."
- "This case was already approved." (or rejected).

A `403` means "You can’t approve or reject refund cases."

### Reject: `POST refund-cases/{id}/reject/`

- Body: `{ "reason": "Course is half done; no refund by policy" }`. The reason is required: "Say why the refund is rejected."
- Nothing is refunded.
- The assignee and the opener get "**Refund case rejected**".

### Delete: `DELETE refund-cases/{id}/`

- Needs `lead.delete_refundcase`. The case's calls stay on the lead.
- An approved case can't be deleted: "An approved case added a refund, so it can’t be deleted."

---

## 9. Batch sheet: the Refund table

`GET course-batches/{id}/students/` (the batch sheet) now has:

- `sections`: `["students", "jrp", "repeat", "otj", "refund"]`. Show a **Refund** table last, like JRP and OTJ.
- Seated rows whose enrollment has an **approved** refund case have `section: "refund"`. They move from their normal table into Refund.
- `refunded`: the batch's **approved** cases, including students no longer in the batch (for example when the approval cancelled the enrollment).
- `refund_open`: the batch's **open** cases. Show a small "Refund requested" badge on those students' rows, or a collapsed "Open refund cases (n)" list.

Each item in `refunded` and `refund_open`:

```json
{
  "case": 5, "reference": "RF-2027-00005", "enrollment": 41, "lead": 88,
  "name": "Sita Rai", "phone": "9800000001", "student_id": "STU-2026-0012",
  "enrollment_status": "active", "still_seated": true,
  "requested_amount": "8000.00", "approved_amount": "6000.00",
  "reason": "Moving abroad next month", "decision_reason": "Agreed on 6000…",
  "assigned_to_name": "Ram", "decided_by_name": "Admin", "decided_at": "…", "opened_at": "…"
}
```

**Refund table columns:**
- student, phone, student ID;
- asked, refunded;
- reason, decision reason;
- decided by and on;
- "Left the batch" when `still_seated` is false.

Each row links to `/refunds/{case}`.

**Counts:** the Refund table's count is `refunded.length`.

---

## 10. Report: `GET refund-cases/report/`

- Needs `lead.view_refundcase`.
- Counts cases **opened** between `from` and `to` (`YYYY-MM-DD`). The default is the last 12 months, up to today.
- It also takes the list's filters: `assigned_to`, `batch`, `course`, `status`, `mine`.

```json
{
  "from": "2026-02-01", "to": "2027-01-01",
  "totals": { "cases": 14, "open": 3, "approved": 8, "rejected": 3, "requested_total": "120000.00", "approved_total": "76000.00" },
  "by_month": [ { "month": "2026-02", "cases": 0, "open": 0, "approved": 0, "rejected": 0, "requested_total": "0", "approved_total": "0" }, "… one per month, oldest first …" ],
  "by_counselor": [ { "user": 7, "name": "Ram", "cases": 6, "open": 1, "approved": 4, "rejected": 1, "requested_total": "…", "approved_total": "…", "calls": 15 } ],
  "by_batch": [ { "batch": 12, "name": "Python B4", "course_name": "Python", "cases": 5, "open": 1, "approved": 3, "rejected": 1, "requested_total": "…", "approved_total": "…" } ],
  "by_course": [ { "course": 3, "name": "Python", "cases": 9, "…": "…" } ]
}
```

- `by_month` has every month in the range, including empty ones, so a chart has no gaps.
- `by_counselor` groups by who the case is **given to**. "Not given to anyone" appears with `user: null`. `calls` is how many calls that person logged on those cases.
- `by_batch` uses the batch at opening. "No batch" appears with `batch: null`.

**Suggested Report tab:**
- A date range (default the last 12 months).
- Total cards: cases, open, approved, rejected, refunded amount.
- A stacked bar chart by month (approved, rejected, open).
- Tables by counselor, batch and course.
- Export: CSV through §4.2 with the same filters, or export the tables client-side.

---

## 11. Notifications (bell)

| When | Who | Title |
|---|---|---|
| Opened with someone assigned, or reassigned | the person it's given to (not if they did it themselves) | "Refund case given to you" |
| Approved | the person it's given to and the person who opened it (not the approver) | "Refund case approved" |
| Rejected | the same | "Refund case rejected" |

The link is `/refunds/{id}`.

---

## 12. Checklist

- [ ] Types: `ApiRefundCase`, `ApiRefundCall`, `ApiRefundFile`, `ApiRefundPick`, `ApiRefundReport`. `ApiLeadCall.refund_case` and `contact`. Batch sheet `refunded` and `refund_open`, and section `"refund"`.
- [ ] Service: list, get, create, patch, delete, approve, reject, calls (get and post), files (add and remove), students search, report, export.
- [ ] Sidebar "Refunds" and the route `/refunds`, `/refunds/{id}`.
- [ ] New case dialog: student picker (§2.1), amount (capped by refundable), reason, parent fields (prefilled), counselor picker, file uploads.
- [ ] Case page: details, money, files, history, calls with the Log call dialog (Student / Parent / Other), Edit, Approve (amount, reason, cancel checkbox), Reject (reason), Delete.
- [ ] List tabs, filters, search and export.
- [ ] Report tab.
- [ ] Batch sheet Refund table, plus the "Refund requested" badge from `refund_open`.
- [ ] Lead call log: the "Refund RF-…" chip when `refund_case` is set.
- [ ] Roles screen: nothing to hard-code (the "Refunds" section comes from the server).
