# Calls branch isolation

## Current behaviour

- A superuser sees calls from every branch and may narrow them with `?branch_id=`.
- A non-staff user with an assigned branch sees only calls whose `LeadCall.branch` equals that branch. The list, summary, team, and export all use the same queryset.
- A non-staff user with no branch sees nothing: the list is empty, the summary has `calls: 0` and `daily: []`, and the export contains only the header row.
- `branch_id` is applied after the staff/non-staff scope. A non-staff user cannot widen the result by passing another branch's id.
- `is_staff` alone does not grant API rights; rights still come from the user's roles/permissions. The account that sees all branches is the superuser.

This matches `apps/lead/views.py` (`GlobalCallViewSet.get_queryset`) and `apps/lead/filters.py` (`GlobalCallFilter.branch_id`).

## Security risk and proposed fix

The current no-branch behaviour fails closed (returns no rows), which is safer than the older "no branch means all data" assumption. The risk is a future change that makes no-branch users fall back to "all rows" or that lets `branch_id` widen the queryset: either would expose every branch's calls, including notes and recording links, to a user who was never assigned to a branch.

Recommended fix (separate change, not applied here):

1. Treat a non-null branch as a required field for non-staff users, or add an explicit `view_all_branches` permission/group instead of relying on `is_staff`.
2. Keep non-staff scoping in `get_queryset` and drop `branch_id` before `filter_queryset` for non-staff users.
3. Add regression tests for list, summary, team, and export with a branchless user and with a branchless user attempting `?branch_id=<other>`.
4. Update the API guide so "no branch" is documented as empty, not as "all data".

This PR does not change the no-branch behaviour; it only adds the branch filter, tests, and this note.