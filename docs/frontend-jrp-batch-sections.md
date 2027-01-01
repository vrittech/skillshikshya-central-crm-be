# Frontend guide: JRP batch at Add student, and the batch sheet sections (requirement 26)

Backend branch: `feat/requirements-unblocked`.

1. When someone adds a student whose **Joins as = JRP**, they can pick the **batch** right there (Add student / lead form / quick add).
2. That student appears under **JRP students** on the batch sheet. Before they enroll, they appear there as **"Not enrolled yet"**.
3. The batch sheet shows its sections in this order: **Students → JRP students → Batch repeat → OTJ**, and each student is in **exactly one** section. A **Refund** section now comes last (requirement 22, see `frontend-refunds.md` §9).

---

## 1. Picking the batch on the lead (`preferred_batch`)

### 1.1 Fields on the lead

`GET/POST/PATCH /api/leads/` and `/api/leads/{id}/` have two new fields:

| Field | Type | Notes |
|---|---|---|
| `preferred_batch` | course batch id or `null` | Write and read. |
| `preferred_batch_name` | string or `null` | Read only. |

### 1.2 The form (`pages/leads/lead-form.tsx`, quick add, Add student)

- Show a **"Batch"** select **only when "Joins as" = JRP** and a **course** (`primary_course`) is picked.
- Options: that course's batches that are **not closed**: `GET /api/course-batches/?course={id}&status=upcoming&status=running` (or the batch picker you already have). Show name and start date. Listing batches needs `course.view_coursebatch`; without it, hide the select.
- Optional: the user can leave it empty.
- When Joins as changes away from JRP, or the course changes, **clear the select**. The server clears a kept batch by itself in those cases, but don't send a stale one.
- In the lead page / side panel, show "Batch: Python B1" (`preferred_batch_name`) for JRP leads, with an edit pencil (same rules).

### 1.3 Errors (400, field `preferred_batch`)

| When | Message |
|---|---|
| Joins as isn't JRP | "Only a JRP student picks a batch here. Set Joins as to JRP." |
| No course picked | "Pick the course first." |
| Batch of another course | "This batch is for another course. Pick a batch of the chosen course." |
| Closed batch | "This batch is closed. Pick an upcoming or running batch." |

### 1.4 What happens later

- **Enrolling:** when the Enroll dialog (`enroll-dialog.tsx`) opens for a JRP lead with a `preferred_batch` of the course being enrolled, **pre-select that batch**. If the dialog sends no `batch`, the server uses `preferred_batch` anyway, as long as it is of that course and has a free seat. A batch picked in the dialog always wins. When the preferred batch is full, the enrollment is made **without a batch** and the dialog should let them pick one.
- **Moving the lead to another workspace** clears `preferred_batch`, because the batch belongs to the old workspace.
- The lead's `preferred_batch` stays after enrolling. It's only a starting choice; where the student actually sits is the enrollment's batch.

---

## 2. The batch sheet: `GET /api/course-batches/{id}/students/`

### 2.1 New keys

```json
{
  "sections": ["students", "jrp", "repeat", "otj"],
  "seated": [ { …, "section": "jrp", … } ],
  "paused": [ … ],
  "moved_out": [ … ],
  "changed_course": [ … ],
  "jrp_waiting": [
    { "lead": 2781, "name": "Eshan …", "phone": "98…", "counselor": 5, "counselor_name": "Asha",
      "added_at": "2026-12-30T09:15:00Z" }
  ]
}
```

- **`sections`**: the order to show the sections of `seated` rows. Use it instead of a hard-coded order.
- Every `seated` row has **one** `section`:
  - `repeat`: a repeat seat (whatever its join type), including "Repeat from Ledger";
  - `jrp`: joined as JRP;
  - `otj`: joined as OTJ;
  - `students`: everyone else.
- **`jrp_waiting`**: JRP leads who picked this batch at Add student and are **not enrolled in its course yet** (no live enrollment). Once they enroll, they leave this list and show as a normal `seated` / pending row.

### 2.2 How the page shows it (`pages/batches/batch-sheet.tsx`)

In this order, each section shown **only when it has rows**:

1. **Students** (`section = "students"`)
2. **JRP students** (`section = "jrp"`), then **below them, the `jrp_waiting` leads** with a grey **"Not enrolled yet"** badge, their counselor, and an **Enroll** button (opens the Enroll dialog with this batch pre-selected). These rows have no money columns and aren't counted in the seats.
3. **Batch repeat** (`section = "repeat"`)
4. **OTJ students** (`section = "otj"`)

Then the other blocks as today: **Moved in** (a state of seated rows: `moved_in: true`, still in their section), **Paused** (`paused`), **Moved out** (`moved_out`), **Changed course** (`changed_course`).

- "Moved in" is a **marker**, not a section: a moved-in JRP student stays under JRP students with a "Moved in from B2" tag.
- The **Refund** section (requirement 22) is last in `sections`: `["students", "jrp", "repeat", "otj", "refund"]`. A refunded student's `section` is `"refund"`, whatever their join type. See `frontend-refunds.md` §9.

### 2.3 Counts

- The section headers show their row counts. `jrp_waiting` rows are counted separately ("2 not enrolled yet").
- Seats taken don't include `jrp_waiting`.

---

## 3. Website form

The public enquiry form doesn't send a batch yet. If the website later adds a batch picker, it can send `preferred_batch` the same way. That's a website change, not needed now.

---

## 4. Checklist

- [ ] Lead form / quick add / Add student: "Batch" select when Joins as = JRP and a course is picked; cleared when either changes; errors shown under the field.
- [ ] Lead page and side panel show the picked batch for JRP leads.
- [ ] Enroll dialog pre-selects `preferred_batch` for the same course.
- [ ] Batch sheet: sections in the order of `sections`, one per row; empty sections hidden.
- [ ] JRP students: `jrp_waiting` rows with "Not enrolled yet" and Enroll.
- [ ] Moved in shown as a tag inside the section, not a section of its own.
