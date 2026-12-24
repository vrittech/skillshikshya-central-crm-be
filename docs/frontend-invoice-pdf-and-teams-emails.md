# Frontend guide: invoice PDF footer and Teams emails

This guide covers two backend changes, on the same working branch as the OTJ work.

**No frontend code change is needed.** The backend makes the email HTML and the invoice PDF, and the frontend only shows what it gets. This guide lists what changed and where to check it, so the screens and any help text match.

---

## 1. Teams emails: no class time or start date

These two emails no longer show the **Class time** and **Starts on** rows:

| Email | Sent from | Template kind |
|---|---|---|
| "You're In!" with the Teams sign-in | Teams licences: give a licence or Send details (`POST /api/teams-licences/`, `POST /api/teams-licences/{id}/send-details/`) | `teams_account` |
| Welcome without Teams (Teams access after payment) | Teams licences: Welcome (`POST /api/teams-licences/welcome/`) | `teams_pending` |

The Details table in both emails is now:

| Row | Value |
|---|---|
| Full Name | Student's name |
| Email Address | Student's email |
| Phone | Student's phone |
| Course Enrolled | Course |
| Batch | Batch name, or "To be assigned" |
| Mode | Batch mode, for example Physical |

- **Class time and Starts on stay in every other email:** the enrollment received email, the invoice email and the payment emails.
- **The previews match the emails.** Settings › Email templates (`POST /api/emails/preview/` and `POST /api/emails/automatic/{kind}/test/`) and the Teams screen's Welcome preview (`POST /api/teams-licences/welcome-preview/`) leave out the same two rows. They return ready HTML, so there is nothing to change on screen.
- The `{{starts_on}}` variable is still offered in the template editor for these two emails. An admin who types it into the words still gets the start date there. Only the table row is gone.

---

## 2. Invoice and receipt PDFs: refund line, new Terms link, "auto-generated"

Both PDFs changed in the same three places, and the attached copies follow:
- **Invoice** (`INV-…`): `GET /api/invoices/{id}/pdf/`, and the PDF attached to the invoice email, for example "Invoice for Video Editing Course in Nepal - Complete Your Payment - Skill Shikshya".
- **Receipt** (`RCT-…`): the same endpoint, and the PDF attached to "Payment Received - Thank You for Your Payment - Skill Shikshya".

1. **New line above the page footer, on every page:**

   > For the refund policy, please follow our [Terms and Conditions](https://skillshikshya.com/terms-of-service).

   It sits just above "Invoice INV-2026-000088 · Page 1 of 1" (or "Payment Receipt RCT-… · Page 1 of 1"). "Terms and Conditions" is a clickable link.

2. **New Terms link.** The note under the signature now reads:

   > Terms and Conditions: [https://skillshikshya.com/terms-of-service](https://skillshikshya.com/terms-of-service)

   On invoices it used to be `https://admin.skillshikshya.com/terms-&-condition`. Receipts had no Terms line before and now have it too. It is a clickable link.

3. **Wording:** "This is a computer-generated invoice." now reads "This is an **auto-generated** invoice." (and "auto-generated receipt" on receipts).

The certificate PDF is unchanged: it has no terms or footer note.

**The invoice email** ("Please read our Terms and Conditions") links to the new address too, since the email and the PDF share one setting.

### Where the address comes from

The address is the backend setting `TERMS_URL`. Its default is now `https://skillshikshya.com/terms-of-service`. A server can override it with the `TERMS_URL` environment variable; none does today, so production uses the new default after deploy. Invoices already emailed keep the old PDF; a PDF opened from the CRM is drawn fresh, so it shows the new text.

---

## 3. Checklist

- [ ] No code change. If the frontend has help text or screenshots that show "computer-generated" or the old terms address, update them. A search of the frontend today finds none.
- [ ] After deploy, check:
  - [ ] Teams licences › Welcome preview: no Class time or Starts on rows.
  - [ ] An invoice's PDF: the refund line above the page number, both links open `https://skillshikshya.com/terms-of-service`, "auto-generated".
  - [ ] A receipt's PDF (and the one attached to the Payment Received email): the same refund line and Terms link, "auto-generated receipt".
