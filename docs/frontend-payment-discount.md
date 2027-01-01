# Frontend guide: more discount when recording a payment

Backend branch: `feat/requirements-unblocked`.

Until now, a discount could be given when enrolling (the discounts on the enrollment), and later only as a separate **money entry** ("Add discount"). Now **Record payment** can give more discount **at the same time**, on any payment: the second, third, and so on.

## 1. The request

`POST /api/leads/{lead}/enrollments/{enrollment}/payments/`: the usual payment body, plus two optional fields:

| Field | Type | Notes |
|---|---|---|
| `discount` | money string, > 0 | More discount given now. Leave out (or `null`) for none. |
| `discount_reason` | text | **Required** when `discount` is sent. Kept on the money entry and in the enrollment history. |

```json
{
  "amount": "20000", "payment_method": "cash", "payment_date": "2026-12-31T10:00:00+05:45",
  "account": 2,
  "discount": "5000", "discount_reason": "Loyal student"
}
```

## 2. What the server does

1. Adds the discount first, as a **discount money entry** (the same as Add discount: it shows in the enrollment's money entries and history, by the user, with the reason).
2. Then checks the payment against what is left **after** the discount: 30,000 owed, 5,000 discount → up to 25,000 can be paid now. Payments still waiting for verification count as paid in this check (as before), though `remaining_amount` drops only once they're verified.
3. Saves the payment and makes its receipt (the receipt's balance already counts the discount).

**All or nothing:** if the discount or the payment is refused, neither is saved.

The reply is the payment, as before. Fetch the enrollment again to show the new balance and the new money entry.

## 3. Who can

- Recording the payment: `lead.add_payment` (as before).
- Giving a discount with it: also `lead.add_adjustment` (the money entries right). **Show the discount fields only with that right**; without it the server answers `403 "You can’t give discounts."`.

## 4. Errors (400)

| Field | Message |
|---|---|
| `discount` | "A discount must be more than 0." |
| `discount` | "A discount can't be more than the fee (NPR 25,000 after earlier discounts and write-offs)." |
| `discount_reason` | "Say why the discount is given." |
| `amount` | "This is more than what is left to pay (NPR 20,000). Check the amount." (counted after the discount) |
| `amount` | "Nothing is left to pay on this enrollment." (e.g. the discount covers everything; then use Add discount alone) |

## 5. The Record payment dialog

- Under Amount, a collapsible **"Add discount"** row (only with `lead.add_adjustment`): Discount amount + Reason (required once an amount is typed).
- Show live: "Left to pay: 30,000 → after discount 25,000". Cap the payment amount hint at the amount left after the discount.
- Works the same from the lead's enrollment card, the student page, Dues and the global Record payment picker.
- The first payment at **Confirm** still uses the enrollment's discounts. This is for later payments, though it works on any payment.
