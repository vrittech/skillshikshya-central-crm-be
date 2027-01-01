# Frontend guide: Ledger › Edit a lead's old-sheet row

Backend branch: `feat/requirements-unblocked`.

## Endpoint

`PATCH /api/leads/{lead}/sheet-rows/{row}/`

- `row` must be one of that lead's rows, as in `GET /api/leads/{lead}/sheet-rows/` or `sheet.id` on a Ledger row. Otherwise the server answers **404**.
- Needs **`lead.change_lead`**. Without it: **403**. Show the Edit button only with `hasPerm("lead.change_lead")`.

Send **only the fields that change**:

```json
{ "course_name": "Demo Java", "call_status": "Called", "enrollment_status": "Enrolled", "remarks": "Joined in 2024" }
```

| Field | Type | Notes |
|---|---|---|
| `course_name` | text, ≤ 255 | `""` clears it. |
| `call_status` | text, ≤ 100 | `""` clears it. |
| `enrollment_status` | `"Enrolled"`, `"Not Enrolled"` or `""` | Any case is accepted and stored as written here. |
| `remarks` | text | The row's "Remarks" column (the sheet calls it "Skill Shikshya team Remarks"). |

## Reply

`200` with the row, in the same shape as `GET …/sheet-rows/`. It has three new fields:

```json
{
  "id": 52, "sheet": "AllCourses", "submitted_at": "…",
  "course_name": "Demo Java", "call_status": "Called", "highlight": "", "enrollment_status": "Enrolled",
  "columns": [["Date", "06/03/2026 10:00:00"], ["Interested Course", "Demo Java"], "…",
              ["Call Status", "Called"], ["Skill Shikshya team Remarks", "Joined in 2024"], ["Enrollment Status", "Enrolled"]],
  "imported_at": "…",
  "edited_by": 7, "edited_by_name": "Mina", "edited_at": "2027-01-01T11:20:00+05:45",
  "edits": [
    { "at": "…", "by": 7, "by_name": "Mina",
      "changes": { "enrollment_status": ["Not Enrolled", "Enrolled"], "remarks": ["Asked about fees", "Joined in 2024"] } }
  ]
}
```

- **`columns` is kept in step.** Each field's column ("Interested Course", "Call Status", "Enrollment Status" and the Remarks column) gets the new value.
  - A missing column is **added at the end**. For example, a row with no remarks gets `["Remarks", "…"]`.
  - A field set to `""` **drops its column**, the way the import leaves blanks out.
- **`edits`** records every change, oldest first: `changes` maps each field to `[old, new]`. `edited_by` and `edited_at` give the last change. They're `null` and `[]` for rows never edited.
- Sending values equal to the current ones changes nothing and adds no entry to `edits`.

## Errors

| Status | Body |
|---|---|
| 400 | `{"enrollment_status": ["Pick Enrolled, Not Enrolled, or leave it empty."]}` |
| 400 | `{"course_name": ["Ensure this field has no more than 255 characters."]}` (and 100 for `call_status`) |
| 403 | `{"detail": "You don't have permission to do this."}` |
| 404 | The row isn't this lead's, or the lead isn't found. |

## What follows on its own

- **Repeat batch:** setting `"Enrolled"` makes the lead's `can_repeat` true on `GET /api/leads/ledger/`, so **Repeat batch** shows. Changing it away from Enrolled turns it off again, unless another of the lead's rows says Enrolled.
- **Ledger filters and counts:** `sheet_enrolled=true/false`, `sheet_course`, `sheet_call_status` and `GET /api/leads/ledger-options/` (`enrolled`, `course`, `call_status`) read the same fields, so they follow at once.
- **Ledger export:** the Course, Call status, Remarks and Enrollment columns show the new values.

## The Edit dialog

1. Edit the lead's **newest** row, which is `sheet` on the Ledger row. Its id is `sheet.id`.
2. Prefill:
   - Course from `sheet.course_name`;
   - Call status from `sheet.call_status`;
   - Enrollment from `sheet.enrollment_status` as a select: Enrolled, Not Enrolled, or empty;
   - Remarks from the column whose name contains "remarks" (case-insensitive) in `sheet.columns`.
3. Send only the changed fields.
4. On 200:
   - Replace the row's `sheet` with the reply.
   - Refresh the Ledger list and `ledger-options`, so the counts and `can_repeat` update.
5. Optional: under the dialog, show "Last edited by {edited_by_name} on {edited_at}" and a small list from `edits`.
