# Frontend guide: one super admin, everyone else by roles (requirement 18)

Backend branch: `feat/requirements-unblocked`.

## 0. What changed, in one minute

**Before:** a user with `is_staff` (shown as "Admin") could do **everything**, whatever their roles. The frontend checked `user.is_staff` in many places.

**Now:**

| Who | What they can do |
|---|---|
| **The super admin** (one user, `is_super_admin: true`) | Everything. Needs no rights. Opens every workspace. The only one who can change or delete the super admin account. |
| **Everyone else** (a "user") | **Exactly** what the rights of their roles allow. Nothing more. `is_staff` gives **nothing**. |

- On deploy, the server keeps **training@skillshikshya.com** as the super admin. **Every other former admin** gets the new role **"Administrator"**, which has every right, plus every workspace. So nobody loses what they could do, but they are now ordinary users with a role. The only thing they lose is changing the super admin's account.
- Nobody becomes super admin from the app. It is handed over on the server (`python manage.py set_super_admin <email>`).

**The rule for the frontend:** show, hide or disable every button, page and menu item **only by the user's rights** (`user_permissions`), plus `is_super_admin` for the few super-admin-only things listed in §4. **Never use `is_staff` or `is_superuser` again.**

---

## 1. Who am I: `GET /api/users/me/`

```json
{
  "id": 9, "name": "Shikhar", "email": "…",
  "is_super_admin": false,
  "is_staff": false, "is_superuser": false,
  "groups": [4],
  "user_permissions": ["lead.add_lead", "lead.view_lead", "…"],
  "open_workspaces": [ { "id": 1, "slug": "b2c", "name": "B2C", … } ]
}
```

- **`is_super_admin`** (new): true for the super admin only.
- **`user_permissions`**: every right the user holds, from all their roles and their own, as `"app.codename"`. **For the super admin it already lists every right**, so `hasPerm` works for them too.
- `is_staff` / `is_superuser` are still sent but **don't use them**. They mean nothing for rights anymore.
- **Fetch `me` again** after the user's roles may have changed (e.g. after saving a role they belong to, after a workspace switch, on window focus). A role change on the server takes effect on the next request, so the UI must refresh its rights.

The same `is_super_admin` field is on every user in `GET /api/users/` and `GET /api/users/{id}/`.

---

## 2. The two helpers to change

### 2.1 `src/context/auth.tsx` → `hasPerm`

```ts
// before
!!user && (user.is_staff || user.is_superuser || !!user.user_permissions?.includes(codename))
// now
!!user && (user.is_super_admin || !!user.user_permissions?.includes(codename))
```

### 2.2 `src/context/role.tsx` → `can`

```ts
// before
if (need === "staff") return !!user?.is_staff;
// now
if (need === "staff") return !!user?.is_super_admin;
```

`"staff"` now means **super admin only**. After this change no capability in `LIVE_PERMS` should need `"staff"` except the super-admin-only ones in §4 (there are none in the map today).

Add the new capability:

```ts
"emails.approve_change": "account.approve_emailchangerequest",
"users.view": "account.view_user",
"users.add": "account.add_user",
"users.delete": "account.delete_user",
```

(`"users.manage": "account.change_user"` stays.)

### 2.3 Types (`src/types/index.ts`)

- `User`: add `is_super_admin: boolean`. Keep `is_staff` / `is_superuser` only as read fields, unused.
- `RegisterPayload` / `UserUpdatePayload`: **remove `is_admin`** (§5.3).
- `src/types/agents.ts` `is_staff`: now true only for the super admin. It's fine to keep or ignore.

---

## 3. Every place that used `is_staff` / `is_superuser`: what to use now

Go through each one. File paths are the current frontend.

| # | File | Today | Change to |
|---|---|---|---|
| 1 | `context/auth.tsx:96` | `is_staff \|\| is_superuser \|\| includes` | §2.1 |
| 2 | `context/role.tsx:308` | `"staff"` → `is_staff` | §2.2 |
| 3 | `components/messages/message-host.tsx:77` | `is_staff \|\| can("messages.stop_any")` | `can("messages.stop_any")` |
| 4 | `components/layout/nav.ts:65-70` (`staffOnly`, `nonStaffOnly`) | hides items by staff | **Remove both flags.** Each item shows by its `cap` / `anyPerm` only. |
| 5 | `components/layout/app-sidebar.tsx:43`, `components/shortcuts/keyboard-shortcuts.tsx:91` | pass `!!user?.is_staff` to `navItemVisible` | drop that argument (with #4) |
| 6 | `nav.ts:138` "Certificate templates" (`nonStaffOnly`) | shown only to non-staff | show it by `anyPerm: CERTIFICATE_TEMPLATE_PERMS` for everyone (super admin included) |
| 7 | `pages/certificates/templates.tsx:11` | staff redirected to Settings | remove the redirect; `canOpen` decides. If the Settings section also shows templates, show it by the same rights. |
| 8 | `pages/online-counseling/index.tsx:1177, 1199` | "TidyCal settings" / "Connect TidyCal" for staff | `can("settings.tidycal")`; otherwise "Ask someone who manages TidyCal to connect it." |
| 9 | `pages/certificates/issue-extras.tsx:186` | link to Settings › Certificate for staff | `can("settings.certificates")` |
| 10 | `pages/leads/components/edit-call-dialog.tsx:90` | remove recording: staff or creator | creator **or** `hasPerm("lead.delete_leadcall")` |
| 11 | `pages/leads/components/voice-notes.tsx:173` | delete voice note: staff or creator | creator **or** `hasPerm("lead.delete_voicenote")` |
| 12 | `pages/roles/index.tsx:82-118` | `isStaff` edits every right | `const isSuper = !!user?.is_super_admin;` A right is editable when `isSuper \|\| hasPerm(r.perm)` (the server refuses the rest) |
| 13 | `pages/users/index.tsx` | `isStaff` / `isAdmin` everywhere | §5.1 |
| 14 | `pages/users/user-form-dialog.tsx` | `isStaff`, `canSetAdmin`, Administrator switch | §5.2–5.3 |
| 15 | `pages/users/email-change.tsx` | `isAdmin` changes at once | §5.4 |
| 16 | `pages/call-minutes/index.tsx` | `isStaff` prop | already fed by `seesAll` (a right). Rename the prop to `seesAll`; no behaviour change |
| 17 | `services/system-settings.service.ts:25`, `services/orbitchat.service.ts:11` | comments "admin only (`is_staff`)" | comments only: "needs the page's settings right" |

Search the code once more for `is_staff`, `is_superuser`, `isStaff`, `isAdmin`, `staffOnly`. **None should be left**, except reading `is_super_admin` for §4.

---

## 4. What only the super admin can do

These are **not** rights; no role gives them.

| Thing | UI |
|---|---|
| Change or delete the **super admin's** user account (name, roles, password, active, email) | Hide **Edit**, **Change email**, **Delete** on the super admin's row unless `me.is_super_admin`. The super admin may edit their own profile, but can't switch themselves off or delete themselves. |
| Become super admin / hand it over | Not in the app (server command). Show nothing. |

Everything else, including Settings pages, roles, workspaces and users, works by rights.

---

## 5. Users screen

### 5.1 List (`pages/users/index.tsx`)

| Element | Show when |
|---|---|
| The page and nav item | `can("users.view")` (`account.view_user`). Without it the list returns only the user themselves. |
| **Export CSV** | `account.view_user`. The CSV columns are now `… Is Active, Super Admin, Roles, …` (no more "Is Staff" / "Is Superuser"). |
| **Add new user** | `account.add_user` |
| **Edit** (row menu) | `account.change_user` (my own profile too: without the right, a user can't edit any user) |
| **Change email** | `account.change_user` **or** `account.approve_emailchangerequest`. Hide on the super admin's row unless I am the super admin. |
| **Resend invite** | `account.add_user`, and the user hasn't confirmed |
| **Add call minutes** | `callminutes.add_callminutestransaction` |
| **Call minutes history** | `callminutes.view_callminutestransaction` |
| **Delete** | `account.delete_user`, not my own row, not the super admin's row |
| Pending email changes block | `account.view_user` (the list needs it), and `account.change_user` or `account.approve_emailchangerequest`. Approve / Reject buttons: `account.approve_emailchangerequest`. |
| Role badges | Show a **"Super admin"** badge when `u.is_super_admin`. Drop the "Admin" badge (`is_staff \|\| is_superuser`); former admins now show the **Administrator** role badge from `groups`. |
| Call minutes balance as a button | `callminutes.add_callminutestransaction` (was staff) |

The roles list (`GET /api/groups/`) can be read by every signed-in user. Load it for everyone who sees the page (`useGroups(true)`), not only staff.

**"Stronger" users.** The server refuses to change, delete, invite or email-change a user who has **any right the editor doesn't have** (unless the editor is the super admin). Message: `"You can’t change {name}: they have rights you don’t have."` (400 on edit; 403 on delete / invite / change email). You don't need to compute this, but you can disable the row's actions when the server says so, or simply show the message.

### 5.2 User form (`user-form-dialog.tsx`)

| Field | Show / send when |
|---|---|
| Name, phone, designation, shifts, targets, weekly offs, "Exclude from …" | as today (editing needs `account.change_user`) |
| **Roles** (`groups`) | `account.change_user` when editing, `account.add_user` when adding. **Not on my own profile** (the server refuses changing your own roles). |
| **Workspaces** | Same rule as Roles. Show it for **every** user being edited (no more "admins open every workspace"), except the super admin's own row, where it's not needed. Only workspaces I can open myself can be given (the server refuses others). |
| **Active** | `account.change_user` when editing someone else (not myself). |
| **Administrator switch** | **Remove it.** |

Sending rules:
- Send `groups`, `workspaces` and `is_active` **only** when the field is shown. If a field is hidden, leave it out of the payload, or it would wipe the user's roles.
- **Never send `is_admin`.** `is_admin: true` is refused with 400 `{"is_admin": ["There is one super admin, handed over only on the server. Give roles instead."]}`. `false` is ignored.

**Roles the editor can give:** only roles whose rights they **all** hold (the super admin: any). Otherwise:
`400 {"groups": ["You can’t give the Administrator role: it has rights you don’t have."]}`.
Show this message under the Roles field. Don't try to work out in advance which roles are givable: some roles (like Administrator) hold rights the Roles screen doesn't list, so only the server can tell.

Other server messages on save:

| When | Message |
|---|---|
| Editing the super admin (not being them) | `"Only the super admin can change the super admin."` |
| The super admin switching themselves off | `{"is_active": ["The super admin can’t be switched off."]}` |
| Changing your own roles / workspaces / active | `{"groups": ["You can’t change your own roles, workspaces or active state."]}` (same for `workspaces`, `is_active`) |
| A workspace you can't open | `{"workspaces": ["You can’t give access to Master class: you can’t open it yourself."]}` |
| A stronger user | `"You can’t change Asha: they have rights you don’t have."` |

### 5.3 Adding a user (`POST /api/auth/register/`)

Needs `account.add_user`. Same rules for `groups` and `workspaces` as above. Without `workspaces` the new user opens every workspace. **No `is_admin`.** To make someone a full admin, give them the **Administrator** role (only someone who has every right, i.e. an Administrator or the super admin, can give it).

### 5.4 Change email (`email-change.tsx`)

| Who | What happens |
|---|---|
| Has `account.approve_emailchangerequest` (or is super admin) | The email changes **at once** (`status: "approved"`). Button text: **"Change email"**. |
| Has only `account.change_user` | A request is made (`status: "pending"`) and waits. Button text: **"Ask for approval"**. |

Replace the `isAdmin` prop with `canApprove = hasPerm("account.approve_emailchangerequest")`.

- Approve / Reject (`POST /api/users/email-changes/{id}/approve/`, `/reject/`) need `account.approve_emailchangerequest`. Without it: 403.
- New messages: `"Only the super admin can change the super admin’s email."`, `"You can’t change Asha’s email: they have rights you don’t have."`, `"You can’t approve or reject email changes."`.

---

## 6. Roles screen (`pages/roles/index.tsx`)

- `GET /api/permissions/grouped/` gains, in the section **"Users, roles and workspaces"**, the group **"Email changes"** with one right: `account.approve_emailchangerequest`, label **"Change and approve"**. The **Users** rights now have descriptions:
  - See: "The Users list and everyone’s details."
  - Add: "Invite users, with roles whose rights they all have themselves."
  - Edit: "Change users whose rights they all have themselves, and ask to change their email."
  - Delete: "Users whose rights they all have themselves."
- There is a new role, **"Administrator"**, holding every right. It's a normal role: it can be renamed, edited or deleted by someone who holds all its rights. Suggest a hint under its name: "Every right. Former admins have it."
- Editing: a user gives or takes away only rights they hold (the super admin: all). Use `is_super_admin` (not `is_staff`) for "can edit every right" (§3 #12).
- Deleting a role whose rights the editor doesn't all hold: 403 (unchanged).

---

## 7. Workspaces

- The super admin opens **every** workspace.
- Everyone else opens **only the workspaces given to them** (`open_workspaces` in `me`). This used to be "admins open every workspace", which is gone. Former admins were given every workspace on deploy, so nothing changes for them.
- When a request is made in a workspace the user can't open, the server answers 403 `{"code": "workspace_denied"}` (unchanged). Switch to one of `open_workspaces`.

---

## 8. Smaller rule changes (server side; the UI only follows `hasPerm`)

| What | Before | Now |
|---|---|---|
| Remove a call's recording | creator or staff | creator or `lead.delete_leadcall` |
| Delete a voice note | creator or staff | creator or `lead.delete_voicenote` |
| See and change everyone's tasks | staff or rights | `tasks.view_all_tasks` / `tasks.change_all_tasks` only |
| Issue certificates early | staff or right | `course.issue_early` |
| Choose Google Chat notices | staff or right | `course.choose_chat_notices` |
| Batch sheet money columns | staff or right | `lead.view_payment` |
| Email about each lead export (if switched on) | every staff user | the super admin and everyone with `lead.view_leadexport` |
| Agents report | staff left out | only the super admin left out; former admins show as agents if they can open the workspace |
| Invite email for the super admin | "as an administrator" | "as the super admin" |

---

## 9. Checklist

- [ ] `hasPerm` and `can("staff")` use `is_super_admin` (§2).
- [ ] No `is_staff` / `is_superuser` / `isStaff` / `isAdmin` / `staffOnly` / `nonStaffOnly` left (§3).
- [ ] Nav, keyboard shortcuts and Certificate templates show by rights only (§3 #4–7).
- [ ] Users page buttons by rights; Super admin badge; no Admin badge (§5.1).
- [ ] User form: Roles / Workspaces / Active by rights; Administrator switch removed; never send `is_admin`; hidden fields left out of the payload (§5.2).
- [ ] Super admin's row: Edit / Change email / Delete only for the super admin (§4).
- [ ] Change email: "Change email" vs "Ask for approval" by `account.approve_emailchangerequest`; Approve / Reject by the same right (§5.4).
- [ ] Roles screen: new "Email changes" right; editable rights by `is_super_admin || hasPerm` (§6).
- [ ] `me` is fetched again when rights may have changed (§1).
- [ ] Test with three logins: the super admin, an "Administrator" role user, and a user with a small role (e.g. Counselor). Every page and button should match their rights.

---

## Appendix: every right, and what it allows

This is the full list the server checks: the same list the Roles screen shows (`GET /api/permissions/grouped/`), in the same order. A user can do something **only** when one of their roles has its right; the super admin can do all of it. Item 17's guide (`frontend-permissions.md`, §A3) says which page and button each former staff-only right belongs to; this list covers every right.

How to read it:
- **See** (`view_…`): show the page, its nav item, its tab on other pages and the lists. Without it, hide them; the API answers 403 or an empty list.
- **Add** (`add_…`): show Add / New / Record buttons.
- **Edit** (`change_…`): show Edit, inline edits and Save. On a settings page, this one right opens and saves it.
- **Delete** (`delete_…`): show Delete / Remove.
- Any other right is one named action, described in its row.
- A button that needs two rights (for example Record payment with a discount: `lead.add_payment` + `lead.add_adjustment`) is shown only when the user has both.

### Leads

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `lead.view_lead` | Lead: See | Open the Leads list and lead pages. Also the overview reports. |
| `lead.add_lead` | Lead: Add | Shows the Add / New buttons for lead. |
| `lead.change_lead` | Lead: Edit | Shows Edit / Save for lead. |
| `lead.delete_lead` | Lead: Delete | Shows Delete for lead. |
| `lead.assign_self` | Lead: Assign themselves | Take an unassigned lead. |
| `lead.transfer_lead` | Lead: Move to another workspace | Move leads that are not students. |
| `lead.export_lead` | Lead: Export | Download the Leads list as Excel or CSV. |
| `lead.purge_lead` | Lead: Delete for good | Empty a lead out of the recycle bin. It can’t be brought back. |
| `lead.view_leadcourseinterest` | Enquiries: See | Shows enquiries: the page or tab, its nav item and the lists. |
| `lead.add_leadcourseinterest` | Enquiries: Add | Shows the Add / New buttons for enquiries. |
| `lead.change_leadcourseinterest` | Enquiries: Edit | Shows Edit / Save for enquiries. |
| `lead.delete_leadcourseinterest` | Enquiries: Delete | Shows Delete for enquiries. |
| `lead.view_leadcall` | Calls: See | Shows calls: the page or tab, its nav item and the lists. |
| `lead.add_leadcall` | Calls: Add | Shows the Add / New buttons for calls. |
| `lead.change_leadcall` | Calls: Edit | Shows Edit / Save for calls. |
| `lead.delete_leadcall` | Calls: Delete | Shows Delete for calls. |
| `lead.view_leadactivity` | Notes: See | Shows notes: the page or tab, its nav item and the lists. |
| `lead.add_leadactivity` | Notes: Add | Shows the Add / New buttons for notes. |
| `lead.change_leadactivity` | Notes: Edit | Shows Edit / Save for notes. |
| `lead.delete_leadactivity` | Notes: Delete | Shows Delete for notes. |
| `lead.view_followup` | Follow-ups: See | Shows follow-ups: the page or tab, its nav item and the lists. |
| `lead.add_followup` | Follow-ups: Add | Shows the Add / New buttons for follow-ups. |
| `lead.change_followup` | Follow-ups: Edit | Shows Edit / Save for follow-ups. |
| `lead.delete_followup` | Follow-ups: Delete | Shows Delete for follow-ups. |
| `lead.view_leaddocument` | Lead document: See | Shows lead document: the page or tab, its nav item and the lists. |
| `lead.add_leaddocument` | Lead document: Add | Shows the Add / New buttons for lead document. |
| `lead.change_leaddocument` | Lead document: Edit | Shows Edit / Save for lead document. |
| `lead.delete_leaddocument` | Lead document: Delete | Shows Delete for lead document. |
| `lead.view_voicenote` | Voice note: See | Shows voice note: the page or tab, its nav item and the lists. |
| `lead.add_voicenote` | Voice note: Add | Shows the Add / New buttons for voice note. |
| `lead.change_voicenote` | Voice note: Edit | Shows Edit / Save for voice note. |
| `lead.delete_voicenote` | Voice note: Delete | Shows Delete for voice note. |
| `lead.view_leadexport` | Lead exports: See the export log | Settings › Lead exports: who exported which leads. |

### Lead setup

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `lead.view_leadstatus` | Lead status: See | Shows lead status: the page or tab, its nav item and the lists. |
| `lead.add_leadstatus` | Lead status: Add | Shows the Add / New buttons for lead status. |
| `lead.change_leadstatus` | Lead status: Edit | Shows Edit / Save for lead status. |
| `lead.delete_leadstatus` | Lead status: Delete | Shows Delete for lead status. |
| `lead.view_leadsource` | Lead source: See | Shows lead source: the page or tab, its nav item and the lists. |
| `lead.add_leadsource` | Lead source: Add | Shows the Add / New buttons for lead source. |
| `lead.change_leadsource` | Lead source: Edit | Shows Edit / Save for lead source. |
| `lead.delete_leadsource` | Lead source: Delete | Shows Delete for lead source. |
| `lead.view_campaign` | Campaign: See | Shows campaign: the page or tab, its nav item and the lists. |
| `lead.add_campaign` | Campaign: Add | Shows the Add / New buttons for campaign. |
| `lead.change_campaign` | Campaign: Edit | Shows Edit / Save for campaign. |
| `lead.delete_campaign` | Campaign: Delete | Shows Delete for campaign. |
| `lead.view_leadpriority` | Lead priority: See | Shows lead priority: the page or tab, its nav item and the lists. |
| `lead.add_leadpriority` | Lead priority: Add | Shows the Add / New buttons for lead priority. |
| `lead.change_leadpriority` | Lead priority: Edit | Shows Edit / Save for lead priority. |
| `lead.delete_leadpriority` | Lead priority: Delete | Shows Delete for lead priority. |
| `lead.view_leadtag` | Lead tag: See | Shows lead tag: the page or tab, its nav item and the lists. |
| `lead.add_leadtag` | Lead tag: Add | Shows the Add / New buttons for lead tag. |
| `lead.change_leadtag` | Lead tag: Edit | Shows Edit / Save for lead tag. |
| `lead.delete_leadtag` | Lead tag: Delete | Shows Delete for lead tag. |
| `lead.view_leadaction` | Actions: See | Shows actions: the page or tab, its nav item and the lists. |
| `lead.add_leadaction` | Actions: Add | Shows the Add / New buttons for actions. |
| `lead.change_leadaction` | Actions: Edit | Shows Edit / Save for actions. |
| `lead.delete_leadaction` | Actions: Delete | Shows Delete for actions. |
| `lead.view_sector` | Sector: See | Shows sector: the page or tab, its nav item and the lists. |
| `lead.add_sector` | Sector: Add | Shows the Add / New buttons for sector. |
| `lead.change_sector` | Sector: Edit | Shows Edit / Save for sector. |
| `lead.delete_sector` | Sector: Delete | Shows Delete for sector. |
| `lead.view_learningmode` | Learning mode: See | Shows learning mode: the page or tab, its nav item and the lists. |
| `lead.add_learningmode` | Learning mode: Add | Shows the Add / New buttons for learning mode. |
| `lead.change_learningmode` | Learning mode: Edit | Shows Edit / Save for learning mode. |
| `lead.delete_learningmode` | Learning mode: Delete | Shows Delete for learning mode. |
| `lead.view_institution` | Institution: See | Shows institution: the page or tab, its nav item and the lists. |
| `lead.add_institution` | Institution: Add | Shows the Add / New buttons for institution. |
| `lead.change_institution` | Institution: Edit | Shows Edit / Save for institution. |
| `lead.delete_institution` | Institution: Delete | Shows Delete for institution. |
| `lead.view_province` | Province: See | Shows province: the page or tab, its nav item and the lists. |
| `lead.add_province` | Province: Add | Shows the Add / New buttons for province. |
| `lead.change_province` | Province: Edit | Shows Edit / Save for province. |
| `lead.delete_province` | Province: Delete | Shows Delete for province. |
| `lead.view_city` | City: See | Shows city: the page or tab, its nav item and the lists. |
| `lead.add_city` | City: Add | Shows the Add / New buttons for city. |
| `lead.change_city` | City: Edit | Shows Edit / Save for city. |
| `lead.delete_city` | City: Delete | Shows Delete for city. |

### Email, SMS and WhatsApp

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `lead.view_emailtemplate` | Email template: See | Shows email template: the page or tab, its nav item and the lists. |
| `lead.add_emailtemplate` | Email template: Add | Shows the Add / New buttons for email template. |
| `lead.change_emailtemplate` | Email template: Edit | Shows Edit / Save for email template. |
| `lead.delete_emailtemplate` | Email template: Delete | Shows Delete for email template. |
| `lead.send_email` | Email template: Send emails | Email one lead, or many at once. |
| `lead.send_sms` | SMS and WhatsApp: Send SMS | To one lead, or many at once. |
| `lead.send_whatsapp` | SMS and WhatsApp: Send WhatsApp messages | To one lead, or many at once. |
| `lead.view_messagetemplate` | Saved SMS / WhatsApp texts: See | Shows saved sms / whatsapp texts: the page or tab, its nav item and the lists. |
| `lead.add_messagetemplate` | Saved SMS / WhatsApp texts: Add | Shows the Add / New buttons for saved sms / whatsapp texts. |
| `lead.change_messagetemplate` | Saved SMS / WhatsApp texts: Edit | Shows Edit / Save for saved sms / whatsapp texts. |
| `lead.delete_messagetemplate` | Saved SMS / WhatsApp texts: Delete | Shows Delete for saved sms / whatsapp texts. |
| `lead.change_messagebatch` | SMS / WhatsApp sends: Stop anyone’s send | Everyone can stop the sends they started. |
| `lead.view_automation` | Automations: See | Shows automations: the page or tab, its nav item and the lists. |
| `lead.add_automation` | Automations: Add | Shows the Add / New buttons for automations. |
| `lead.change_automation` | Automations: Edit | Shows Edit / Save for automations. |
| `lead.delete_automation` | Automations: Delete | Shows Delete for automations. |
| `global_config.change_autoemail` | Automatic emails: Manage | Email templates › Automatic: the words, switches and CC of every automatic email, and the payment reminders (days, SMS and WhatsApp). |
| `global_config.change_emaildesign` | Email design: Manage | Email templates › Design: logo, colours and footer. |

### Students and enrollments

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `student.view_student` | Student: See | Shows student: the page or tab, its nav item and the lists. |
| `student.add_student` | Student: Add | Shows the Add / New buttons for student. |
| `student.change_student` | Student: Edit | Shows Edit / Save for student. |
| `student.delete_student` | Student: Delete | Shows Delete for student. |
| `student.transfer_student` | Student: Move to another workspace | The student and their lead move. Enrollments, payments, invoices and certificates stay in the old workspace, still linked to the student. |
| `student.view_studentdocument` | Student document: See | Shows student document: the page or tab, its nav item and the lists. |
| `student.add_studentdocument` | Student document: Add | Shows the Add / New buttons for student document. |
| `student.change_studentdocument` | Student document: Edit | Shows Edit / Save for student document. |
| `student.delete_studentdocument` | Student document: Delete | Shows Delete for student document. |
| `lead.view_enrollment` | Enrollment: See | Shows enrollment: the page or tab, its nav item and the lists. |
| `lead.add_enrollment` | Enrollment: Add | Shows the Add / New buttons for enrollment. |
| `lead.change_enrollment` | Enrollment: Edit | Shows Edit / Save for enrollment. |
| `lead.change_sale_agent` | Enrollment: Change the counselor of a sale | Who gets the credit for an enrollment. |
| `lead.delete_enrollment` | Enrollment: Delete | Shows Delete for enrollment. |
| `lead.view_teamslicence` | Teams licences: See | Shows teams licences: the page or tab, its nav item and the lists. |
| `lead.add_teamslicence` | Teams licences: Add | Shows the Add / New buttons for teams licences. |
| `lead.change_teamslicence` | Teams licences: Edit | Shows Edit / Save for teams licences. |
| `lead.delete_teamslicence` | Teams licences: Delete | Shows Delete for teams licences. |
| `lead.view_teamsaccount` | Teams accounts: See | Shows teams accounts: the page or tab, its nav item and the lists. |
| `lead.add_teamsaccount` | Teams accounts: Add | Shows the Add / New buttons for teams accounts. |
| `lead.change_teamsaccount` | Teams accounts: Edit | Shows Edit / Save for teams accounts. |
| `lead.delete_teamsaccount` | Teams accounts: Delete | Shows Delete for teams accounts. |

### Courses and batches

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `course.view_course` | Course: See | Shows course: the page or tab, its nav item and the lists. |
| `course.add_course` | Course: Add | Shows the Add / New buttons for course. |
| `course.change_course` | Course: Edit | Shows Edit / Save for course. |
| `course.delete_course` | Course: Delete | Shows Delete for course. |
| `course.view_coursecategory` | Course category: See | Shows course category: the page or tab, its nav item and the lists. |
| `course.add_coursecategory` | Course category: Add | Shows the Add / New buttons for course category. |
| `course.change_coursecategory` | Course category: Edit | Shows Edit / Save for course category. |
| `course.delete_coursecategory` | Course category: Delete | Shows Delete for course category. |
| `course.view_coursebatch` | Batches: See | Shows batches: the page or tab, its nav item and the lists. |
| `course.add_coursebatch` | Batches: Add | Shows the Add / New buttons for batches. |
| `course.change_coursebatch` | Batches: Edit | Shows Edit / Save for batches. |
| `course.delete_coursebatch` | Batches: Delete | Shows Delete for batches. |
| `course.view_batch` | Shifts: See | Shows shifts: the page or tab, its nav item and the lists. |
| `course.add_batch` | Shifts: Add | Shows the Add / New buttons for shifts. |
| `course.change_batch` | Shifts: Edit | Shows Edit / Save for shifts. |
| `course.delete_batch` | Shifts: Delete | Shows Delete for shifts. |
| `course.view_batchcost` | Batch cost: See | Shows batch cost: the page or tab, its nav item and the lists. |
| `course.add_batchcost` | Batch cost: Add | Shows the Add / New buttons for batch cost. |
| `course.change_batchcost` | Batch cost: Edit | Shows Edit / Save for batch cost. |
| `course.delete_batchcost` | Batch cost: Delete | Shows Delete for batch cost. |
| `course.view_batchclosing` | Batch closing: See | Shows batch closing: the page or tab, its nav item and the lists. |
| `course.add_batchclosing` | Batch closing: Add | Shows the Add / New buttons for batch closing. |
| `course.change_batchclosing` | Batch closing: Edit | Shows Edit / Save for batch closing. |
| `course.delete_batchclosing` | Batch closing: Delete | Shows Delete for batch closing. |
| `course.delete_certificate` | Certificate: Delete | Shows Delete for certificate. |
| `course.issue_early` | Certificate: Issue early | Give a certificate before the batch is complete. |
| `course.choose_chat_notices` | Certificate: Choose Google Chat notices | When giving certificates. |
| `course.view_certificatetemplate` | Certificate template: See | Shows certificate template: the page or tab, its nav item and the lists. |
| `course.add_certificatetemplate` | Certificate template: Add | Shows the Add / New buttons for certificate template. |
| `course.change_certificatetemplate` | Certificate template: Edit | Shows Edit / Save for certificate template. |
| `course.delete_certificatetemplate` | Certificate template: Delete | Shows Delete for certificate template. |

### Refunds

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `lead.view_refundcase` | Refund cases: See all | The Refunds section with every case, and the refund report. Without it, a user sees only the cases given to them or that they opened. |
| `lead.add_refundcase` | Refund cases: Open a case | Pick a student and open a refund case: amount asked, reason, files, and the counselor who calls them. |
| `lead.change_refundcase` | Refund cases: Edit | Change an open case (amount asked, reason, parent’s number, who it is given to, files) and log calls on any open case. |
| `lead.delete_refundcase` | Refund cases: Delete | Delete a case that wasn’t approved. |
| `lead.decide_refundcase` | Refund cases: Approve or reject | Approve a case with the amount refunded (it adds a refund to the enrollment), or reject it, each with a reason. |

### Money

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `lead.view_payment` | Payment: See | Payments, and the money reports: revenue, who owes, batch profit. |
| `lead.add_payment` | Payment: Add | Shows the Add / New buttons for payment. |
| `lead.change_payment` | Payment: Edit | Confirm, void, move to another account and make a new receipt. Also ask for an edit (amount, date, account, reference, note), which someone else approves. |
| `lead.delete_payment` | Payment: Delete | Shows Delete for payment. |
| `lead.add_paymentchange` | Payment corrections: Ask for a correction | Ask to change a payment’s amount, date, account, reference or note. It is applied when someone else approves it. |
| `lead.approve_paymentchangerequest` | Payment corrections: Approve or reject | See every payment correction that waits, and approve or reject it. Nobody decides their own, not even the super admin. |
| `lead.view_paymentplan` | Payment plan: See | Shows payment plan: the page or tab, its nav item and the lists. |
| `lead.add_paymentplan` | Payment plan: Add | Shows the Add / New buttons for payment plan. |
| `lead.change_paymentplan` | Payment plan: Edit | Shows Edit / Save for payment plan. |
| `lead.delete_paymentplan` | Payment plan: Delete | Shows Delete for payment plan. |
| `lead.view_installment` | Installment: See | Shows installment: the page or tab, its nav item and the lists. |
| `lead.add_installment` | Installment: Add | Shows the Add / New buttons for installment. |
| `lead.change_installment` | Installment: Edit | Shows Edit / Save for installment. |
| `lead.delete_installment` | Installment: Delete | Shows Delete for installment. |
| `lead.view_adjustment` | Money entries: See | Shows money entries: the page or tab, its nav item and the lists. |
| `lead.add_adjustment` | Money entries: Add | Shows the Add / New buttons for money entries. |
| `lead.change_adjustment` | Money entries: Edit | Shows Edit / Save for money entries. |
| `lead.delete_adjustment` | Money entries: Delete | Shows Delete for money entries. |
| `invoices.view_invoice` | Invoice: See | Shows invoice: the page or tab, its nav item and the lists. |
| `invoices.add_invoice` | Invoice: Add | Shows the Add / New buttons for invoice. |
| `invoices.change_invoice` | Invoice: Edit | Shows Edit / Save for invoice. |
| `invoices.delete_invoice` | Invoice: Delete | Shows Delete for invoice. |
| `invoices.resend_invoice` | Invoice: Email again | Send an invoice or receipt to the student again. |
| `invoices.cancel_invoice` | Invoice: Cancel | Cancel an invoice. A cancelled invoice is never sent. |
| `lead.view_paymentaccount` | Payment account: See | Shows payment account: the page or tab, its nav item and the lists. |
| `lead.add_paymentaccount` | Payment account: Add | Shows the Add / New buttons for payment account. |
| `lead.change_paymentaccount` | Payment account: Edit | Shows Edit / Save for payment account. |
| `lead.delete_paymentaccount` | Payment account: Delete | Shows Delete for payment account. |

### Mentors

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `lead.view_mentor` | Mentor: See | Shows mentor: the page or tab, its nav item and the lists. |
| `lead.add_mentor` | Mentor: Add | Shows the Add / New buttons for mentor. |
| `lead.change_mentor` | Mentor: Edit | Shows Edit / Save for mentor. |
| `lead.delete_mentor` | Mentor: Delete | Shows Delete for mentor. |
| `lead.view_mentorpayment` | Mentor payments (batches): See | What each course batch’s mentors are paid, and the monthly totals. |
| `lead.add_mentorpayment` | Mentor payments (batches): Add | Shows the Add / New buttons for mentor payments (batches). |
| `lead.change_mentorpayment` | Mentor payments (batches): Edit | Change a payment and mark payments paid. |
| `lead.delete_mentorpayment` | Mentor payments (batches): Delete | Shows Delete for mentor payments (batches). |

### B2B

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `lead.view_visit` | Visit: See | Shows visit: the page or tab, its nav item and the lists. |
| `lead.add_visit` | Visit: Add | Shows the Add / New buttons for visit. |
| `lead.change_visit` | Visit: Edit | Shows Edit / Save for visit. |
| `lead.delete_visit` | Visit: Delete | Shows Delete for visit. |
| `lead.view_training` | Training: See | Shows training: the page or tab, its nav item and the lists. |
| `lead.add_training` | Training: Add | Shows the Add / New buttons for training. |
| `lead.change_training` | Training: Edit | Shows Edit / Save for training. |
| `lead.delete_training` | Training: Delete | Shows Delete for training. |
| `lead.view_expense` | Expense: See | Shows expense: the page or tab, its nav item and the lists. |
| `lead.add_expense` | Expense: Add | Shows the Add / New buttons for expense. |
| `lead.change_expense` | Expense: Edit | Shows Edit / Save for expense. |
| `lead.delete_expense` | Expense: Delete | Shows Delete for expense. |

### OTJ

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `otj.view_partner` | Partner: See | Shows partner: the page or tab, its nav item and the lists. |
| `otj.add_partner` | Partner: Add | Shows the Add / New buttons for partner. |
| `otj.change_partner` | Partner: Edit | Shows Edit / Save for partner. |
| `otj.delete_partner` | Partner: Delete | Shows Delete for partner. |
| `otj.view_otjbatch` | OTJ batches: See | Shows otj batches: the page or tab, its nav item and the lists. |
| `otj.add_otjbatch` | OTJ batches: Add | Shows the Add / New buttons for otj batches. |
| `otj.change_otjbatch` | OTJ batches: Edit | Shows Edit / Save for otj batches. |
| `otj.delete_otjbatch` | OTJ batches: Delete | Shows Delete for otj batches. |
| `otj.view_otjmember` | OTJ members: See | Shows otj members: the page or tab, its nav item and the lists. |
| `otj.add_otjmember` | OTJ members: Add | Shows the Add / New buttons for otj members. |
| `otj.change_otjmember` | OTJ members: Edit | Shows Edit / Save for otj members. |
| `otj.delete_otjmember` | OTJ members: Delete | Shows Delete for otj members. |
| `otj.view_otjpayment` | OTJ payments: See | Shows otj payments: the page or tab, its nav item and the lists. |
| `otj.add_otjpayment` | OTJ payments: Add | Shows the Add / New buttons for otj payments. |
| `otj.change_otjpayment` | OTJ payments: Edit | Shows Edit / Save for otj payments. |
| `otj.delete_otjpayment` | OTJ payments: Delete | Shows Delete for otj payments. |

### Tasks and call minutes

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `tasks.view_all_tasks` | Task: See everyone’s tasks | Everyone sees their own. |
| `tasks.change_all_tasks` | Task: Change everyone’s tasks | Everyone changes their own. |
| `callminutes.view_callminutestransaction` | Call minutes: See everyone’s | Everyone’s balance and history. Everyone sees their own. |
| `callminutes.add_callminutestransaction` | Call minutes: Add minutes | Top up a user’s call minutes. |
| `lead.view_notification` | Notification: See | Shows notification: the page or tab, its nav item and the lists. |
| `lead.add_notification` | Notification: Add | Shows the Add / New buttons for notification. |
| `lead.change_notification` | Notification: Edit | Shows Edit / Save for notification. |
| `lead.delete_notification` | Notification: Delete | Shows Delete for notification. |

### Users, roles and workspaces

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `account.view_user` | Users: See | The Users list and everyone’s details. |
| `account.add_user` | Users: Add | Invite users, with roles whose rights they all have themselves. |
| `account.change_user` | Users: Edit | Change users whose rights they all have themselves, and ask to change their email. |
| `account.delete_user` | Users: Delete | Users whose rights they all have themselves. |
| `account.approve_emailchangerequest` | Email changes: Change and approve | Change a user’s sign-in email at once, and approve or reject the changes others ask for. |
| `auth.add_group` | Roles: Add | Only with rights they have themselves. |
| `auth.change_group` | Roles: Edit | Give or take away only rights they have themselves. |
| `auth.delete_group` | Roles: Delete | Only a role whose rights they all have. |
| `workspace.add_workspace` | Workspaces: Add | Settings › Workspaces. |
| `workspace.change_workspace` | Workspaces: Rename and reorder | Settings › Workspaces. |
| `workspace.delete_workspace` | Workspaces: Delete | Only an empty workspace. |

### Settings

| Right | Roles screen | What it allows in the UI |
|---|---|---|
| `global_config.change_organisationsettings` | Settings › Organisation: Manage | Name, address and contact details on PDFs and emails. |
| `global_config.change_emailsettings` | Settings › Email (SMTP): Manage | The mail server emails go out from, and its password. |
| `global_config.change_storagesettings` | Settings › Cloud storage: Manage | Where files are kept, and its keys. |
| `global_config.change_certificatesettings` | Settings › Certificates: Manage | Certificate signatures and Google Chat notices. |
| `global_config.change_leadexportsettings` | Settings › Lead exports: Manage | Whether the super admin and those who see the export log get an email about each export. |
| `global_config.change_tidycalsettings` | Settings › TidyCal: Manage | The TidyCal account and its live updates. |
| `global_config.change_fonepaysettings` | Settings › Fonepay: Manage | The Fonepay merchant account for online payments. |
| `global_config.change_messagingsettings` | Settings › SMS and WhatsApp: Manage | The Easy Service and Branding Beam accounts and keys. |
| `orbitchat.change_orbitchatsettings` | Settings › Orbit chat: Manage | The Orbit chat account and the contact sync. |
