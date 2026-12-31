# Lead App — Calls API Guide

**Base URL:** `http://localhost:8188`

## Endpoints

All CRUD endpoints are nested under a specific lead. A flat cross-lead call log is also available.

| Method | Endpoint | Description | Access |
|--------|----------|-------------|--------|
| GET | `/api/calls/` | **All calls across leads** (paginated, newest first) | `lead.view_leadcall` |
| GET | `/api/calls/summary/` | Totals, calls per day and top callers for the same filters | `lead.view_leadcall` |
| GET | `/api/calls/export/` | The same calls, every page, as a CSV file | `lead.view_leadcall` |
| GET | `/api/calls/branches/` | The branches the super admin can narrow to (`[]` for everyone else) | `lead.view_leadcall` |
| GET | `/api/leads/{lead_id}/calls/` | List calls for one lead (paginated) | Authenticated |
| POST | `/api/leads/{lead_id}/calls/` | Add a call (consumes call minutes) | Staff or `lead.add_leadcall` permission |
| GET | `/api/leads/{lead_id}/calls/{id}/` | Get call detail | Authenticated |
| PATCH | `/api/leads/{lead_id}/calls/{id}/` | Update call notes/outcome etc. | Staff or `lead.change_leadcall` permission |

> **DELETE is disabled** — call records are permanent and cannot be deleted via the API (`405 Method Not Allowed`), so the call-minutes ledger stays trustworthy.

## Global Call Log — `GET /api/calls/`

Read-only list of every call across all leads, **branch-scoped** (see [Branch scoping](#branch-scoping)). Ordered by `call_timestamp` descending by default.

**Query params** (the summary and the export take the same ones, except `page` / `page_size`):

| Parameter | Description |
|-----------|-------------|
| `direction` | `inbound`, `outbound` or `whatsapp` |
| `outcome` | Exact outcome text (a lead status name) |
| `created_by` | User ID — calls logged by that user |
| `student` | Student ID — calls on the lead linked to that student |
| `lead` | Lead ID |
| `date_from` / `date_to` | Whole **Nepal** days, `YYYY-MM-DD`, both included. `date_to=2026-10-28` takes calls up to 23:59:59 NPT that day, whatever the server's time zone |
| `call_timestamp__gte` / `__lte` | Date/time range (ISO 8601) |
| `branch_id` | Super admin only: one branch. Ignored for everyone else |
| `search` | Matches caller, the name of the user who logged it, phone number, outcome, notes, lead name & reference number |
| `ordering` | `call_timestamp`, `duration_seconds`, `created_at` (prefix `-` for desc) |
| `page` / `page_size` | Standard pagination |

**Example response row:**
```json
{
    "id": 24,
    "lead": 101,
    "lead_name": "Sita Kumari InvoiceTest",
    "lead_reference_number": "LD-2026-000086",
    "call_timestamp": "2026-08-26T05:48:13Z",
    "direction": "outbound",
    "caller": "9",
    "caller_name": "Shikhar",
    "phone_number": "9877700111",
    "duration_seconds": 270,
    "duration_formatted": "04:30",
    "outcome": "Interested",
    "notes": "",
    "recording_url": null,
    "recording": null,
    "next_followup_at": null,
    "next_action": null,
    "created_by": 9,
    "created_by_name": "Shikhar",
    "created_at": "2026-08-26T05:48:20Z"
}
```

`duration_formatted` is `MM:SS`. `caller_name` is the caller as a name: the Log call form saves the user's id in `caller`, and `caller_name` turns that back into their name (any other text is returned as it is).

## Calls Summary — `GET /api/calls/summary/`

The figures above the Calls list. Takes the list's filters and search, so `total_calls` always equals the list's `count` for the same query string. Three database queries, however many calls match.

```
GET /api/calls/summary/?date_from=2026-10-27&date_to=2026-10-28&direction=outbound
```

**Response:**
```json
{
    "total_calls": 128,
    "inbound": 40,
    "outbound": 85,
    "whatsapp": 3,
    "total_seconds": 30210,
    "total_formatted": "08:23:30",
    "avg_seconds": 236,
    "connected_calls": 110,
    "connect_rate": 0.859,
    "leads": 97,
    "by_day": [
        {"date": "2026-10-27", "calls": 58, "seconds": 14100},
        {"date": "2026-10-28", "calls": 70, "seconds": 16110}
    ],
    "by_user": [
        {"user_id": 5, "name": "Shikhar", "calls": 44, "seconds": 9980},
        {"user_id": null, "name": "Unknown", "calls": 2, "seconds": 31}
    ]
}
```

| Field | Meaning |
|-------|---------|
| `total_calls` | Calls that match. `inbound` + `outbound` + `whatsapp` add up to it |
| `total_seconds` / `total_formatted` | Talk time, in seconds and as `HH:MM:SS` |
| `avg_seconds` | `total_seconds / total_calls`, rounded; `0` with no calls |
| `connected_calls` | Calls that lasted more than 0 seconds |
| `connect_rate` | `connected_calls / total_calls`, 0 to 1, three decimals; `0` with no calls |
| `leads` | Different leads called |
| `by_day` | One row per **Nepal** day that has calls, oldest first. A call at 23:00 NPT belongs to that day. Days with no calls are left out |
| `by_user` | The 10 users who logged the most calls, most first. A call with no `created_by` is counted under `user_id: null`, `name: "Unknown"` |

With no matching calls every number is `0` and both lists are empty.

## Calls Export — `GET /api/calls/export/`

Every call the list would show for the same filters, search and `ordering` (all pages), as a CSV download named `calls-YYYY-MM-DD.csv` (today's date in Nepal).

```
GET /api/calls/export/?created_by=9&date_from=2026-10-01&date_to=2026-10-31
```

**Columns, in order:** `Date & time (NPT)`, `Direction`, `Lead`, `Reference`, `Phone`, `Caller`, `Logged by`, `Duration (MM:SS)`, `Seconds`, `Outcome`, `Notes`, `Recording`.

- **Encoding:** UTF-8 with a byte order mark, so Excel shows Nepali (Devanagari) names.
- **Formulas:** a text cell that starts with `=`, `+`, `-`, `@`, a tab or a carriage return is written with a `'` in front, so a spreadsheet shows it as text and never runs it. A note `=HYPERLINK(...)` is exported as `'=HYPERLINK(...)`.
- **Recording:** the call's `recording_url`, else the address of its uploaded recording (`/api/leads/{lead_id}/calls/{id}/recording/`, needs sign-in), else empty.
- **Size:** the response is streamed and the rows come from one query, so a long export does not wait for the whole file or hold it in memory. Fetch it with the session cookie (a plain link from another site won't be signed in).

## Branch scoping

`/api/calls/`, `/api/calls/{id}/`, `/api/calls/summary/` and `/api/calls/export/` share one wall (`BranchFilterBackend` in `apps/global_config/filters.py`):

| User | Sees |
|------|------|
| Super admin | Every branch; `?branch_id=X` narrows to one |
| User with a branch | Only calls whose `branch` is theirs. `?branch_id=` is ignored, and a call of another branch is `404` |
| User with no branch (not the super admin) | Every branch — a known gap, see the pull request that added this section |

A call's branch is set when it is logged: the logging user's branch, or the lead's branch when the super admin logs it. `GET /api/calls/branches/` returns `[{"id": 1, "name": "Biratnagar"}, ...]` (active branches) for the super admin and `[]` for everyone else; the Calls page shows its branch picker only when the list is not empty.

## Call Minutes Deduction

Creating a call **deducts minutes from the requesting user's balance**:

- Minutes charged = the call's **exact `duration_seconds`** (no rounding). A 4m30s (270s) call deducts exactly 270 seconds; a 0-second call is recorded but deducts nothing.
- If the balance is lower than the required minutes, the call is **rejected** with:
  ```json
  { "detail": "Insufficient call minutes (required 270 seconds, available 120 seconds)." }
  ```
- On success, the response includes: `seconds_used`, `remaining_seconds`, plus floored `minutes_used` / `remaining_minutes` for convenience.
- Every deduction writes a row in the immutable ledger in **seconds** (see [Call Minutes](account_app_apis_guide.md#call-minutes)).
- `duration_seconds` and `caller` are **locked after creation** — PATCH requests silently ignore changes to them.

### Flexible duration input (`duration_input`)

Send `duration_input` instead of `duration_seconds` — the backend parses these formats into seconds:

| Input | Meaning | Stored |
|-------|---------|--------|
| `"4:19"` | 4 min 19 sec | `259` |
| `"4.19"` | 4 min 19 sec (dot = MM.SS) | `259` |
| `"04:19"` | 4 min 19 sec (leading zero) | `259` |
| `"4m19s"` | 4 min 19 sec (suffix) | `259` |
| `"1:02:30"` | 1 hr 2 min 30 sec | `3750` |
| `"259"` | raw seconds | `259` |
| `"4.5"` | 4 min **05** sec (single digit = seconds, zero-padded) | `245` |
| `"7.89"` | **carries**: 7 min 89 sec → 8 min 29 sec | `509` |
| `"7:89"` | carries: 8 min 29 sec | `509` |

> **Overflow carry:** any seconds/minutes part ≥ 60 automatically rolls up (stopwatch style) — `7.89` → 8:29, `1:99:99` → 2:40:39.

**Request:**
```json
{
    "call_timestamp": "2026-08-26T05:48:00Z",
    "caller": "Counselor",
    "phone_number": "9800000001",
    "duration_input": "4:19",
    "outcome": "Interested"
}
```
Invalid formats return `400 {"duration_input": ["Invalid duration format: …"]}`. The plain integer `duration_seconds` field is still accepted unchanged.

### Formatted duration in responses

Every call response includes `duration_formatted` (`"MM:SS"`, e.g. `"04:19"`) for display.

**Example POST response (201):**
```json
{
    "id": 21,
    "duration_seconds": 259,
    "duration_formatted": "04:19",
    "seconds_used": 259,
    "remaining_seconds": 330,
    "minutes_used": 4,
    "remaining_minutes": 5,
    "...": "…other standard fields…"
}
```

---

## Model Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | Auto-generated |
| `lead` | int (FK, read-only) | Auto-set from URL |
| `call_timestamp` | datetime | When the call occurred |
| `direction` | string | `inbound` or `outbound` |
| `caller` | string | Caller name |
| `phone_number` | string | Phone number called/received |
| `duration_seconds` | int | Duration in seconds |
| `duration_input` | string (write-only) | Flexible duration input — accepts `"4:19"`, `"4.19"`, `"04:19"`, `"4m19s"`, raw seconds, `"H:MM:SS"`. Parsed to `duration_seconds`. |
| `duration_formatted` | string (read-only) | Display format `"MM:SS"` (e.g. `"04:19"`) |
| `outcome` | string | Call outcome description |
| `notes` | text | Notes |
| `recording_url` | string | URL to call recording |
| `next_followup_at` | datetime | Suggested next followup time |
| `next_action` | text | Suggested next action |
| `branch` | int (FK) | Branch ID |
| `created_by` | int (FK, read-only) | Auto-set |
| `created_by_name` | string (read-only) | Creator display name |
| `created_at` | datetime (read-only) | Created timestamp |

### Auto-updates on Lead

When a call is created, the parent lead is automatically updated:

| Lead field | Effect |
|------------|--------|
| `last_contact_at` | Set to `call_timestamp` if newer than existing value |
| `lead_score` | Recalculated (engagement factor) |

---

## POST `/api/leads/{lead_id}/calls/` — Add a Call

**Request:**
```json
{
    "call_timestamp": "2026-07-21T12:00:00Z",
    "direction": "inbound",
    "caller": "Rahul Sharma",
    "phone_number": "9812345678",
    "duration_seconds": 120,
    "outcome": "Interested, requested demo",
    "notes": "Wants to know about pricing",
    "recording_url": null,
    "next_followup_at": null,
    "next_action": null
}
```

`direction` options: `inbound`, `outbound`

---

## GET `/api/leads/{lead_id}/calls/` — List Calls

**Query params:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `direction` | string | Filter by direction (`inbound`, `outbound`) |
| `call_timestamp__gte` | datetime | Called after |
| `call_timestamp__lte` | datetime | Called before |
| `ordering` | string | Order by `call_timestamp`, `duration_seconds` (prefix `-` for desc) |
| `page` | int | Page number |
| `page_size` | int | Items per page (max 100) |

**Examples:**
```
GET /api/leads/1/calls/?direction=inbound
GET /api/leads/1/calls/?call_timestamp__gte=2026-07-01T00:00:00Z
GET /api/leads/1/calls/?ordering=-call_timestamp
```

---

## PATCH `/api/leads/{lead_id}/calls/{id}/` — Update Call

```json
{
    "outcome": "Demo scheduled for July 25",
    "next_followup_at": "2026-07-25T10:00:00Z"
}
```

---

## DELETE `/api/leads/{lead_id}/calls/{id}/` — Delete Call

**Response:** `204 No Content`
