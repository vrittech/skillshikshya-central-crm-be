from django.conf import settings
from django.contrib.auth.management import create_permissions
from django.db import migrations, models
import django.db.models.deletion
from django.utils import timezone


def prepare_existing_rows(apps, schema_editor):
    """Move old edit rows and roles onto the correction workflow.

    A pending row from the direct-edit feature has no whole-payment snapshot,
    so it must not be approved by the new two-person workflow. Marking it
    Outdated is the safe outcome: the payment is untouched and someone can
    ask again.
    """
    PaymentChange = apps.get_model('lead', 'PaymentChange')
    for change in PaymentChange.objects.select_related('payment').all():
        if change.payment_id is None:
            continue
        change.enrollment_id = change.payment.enrollment_id
        if change.status == 'pending':
            change.status = 'outdated'
            change.decided_at = timezone.now()
            change.reject_reason = 'This old edit request must be asked again under the correction workflow.'
        change.save(update_fields=['enrollment', 'status', 'decided_at', 'reject_reason'])

    # The old "ask for an edit" right is replaced by approving requests. Roles
    # that could edit/approve payments before keep deciding requests, so day to
    # day work does not stop after deploy.
    app_config = apps.get_app_config('lead')
    app_config.models_module = True
    create_permissions(app_config, apps=apps, verbosity=0)
    app_config.models_module = None
    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    old_ask = Permission.objects.filter(content_type__app_label='lead', codename='add_paymentchange').first()
    approve = Permission.objects.filter(content_type__app_label='lead', codename='approve_paymentchangerequest').first()
    change_payment = Permission.objects.filter(content_type__app_label='lead', codename='change_payment').first()
    if approve is not None:
        who = Group.objects.none()
        if change_payment is not None and change_payment.pk is not None:
            who = Group.objects.filter(permissions=change_payment)
        if old_ask is not None:
            who = (who | Group.objects.filter(permissions=old_ask)).distinct()
        for group in who:
            group.permissions.add(approve)
        for group in Group.objects.filter(name__iexact='Administrator'):
            group.permissions.add(approve)
    if old_ask is not None:
        old_ask.group_set.clear()
        old_ask.delete()


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('lead', '0092_sheet_row_edits'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='paymentchange',
            options={
                'ordering': ['-created_at', '-id'],
                'permissions': [('approve_paymentchangerequest', 'Can approve or reject payment corrections')],
            },
        ),
        migrations.AddField(
            model_name='paymentchange',
            name='enrollment',
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name='payment_changes', to='lead.enrollment',
            ),
        ),
        migrations.AddField(
            model_name='paymentchange',
            name='snapshot',
            field=models.JSONField(default=dict),
        ),
        migrations.AlterField(
            model_name='paymentchange',
            name='payment',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='changes', to='lead.payment',
            ),
        ),
        migrations.AlterField(
            model_name='paymentchange',
            name='status',
            field=models.CharField(
                choices=[
                    ('pending', 'Waiting for approval'), ('approved', 'Approved'),
                    ('rejected', 'Rejected'), ('outdated', 'Outdated'), ('cancelled', 'Withdrawn'),
                ],
                default='pending', max_length=10,
            ),
        ),
        migrations.AlterField(
            model_name='enrollmenthistory',
            name='action',
            field=models.CharField(
                choices=[
                    ('confirm', 'Confirm'), ('join_batch', 'Join batch'), ('cancel', 'Cancel'),
                    ('reinstate', 'Reinstate'), ('switch_batch', 'Switch batch'),
                    ('change_shift', 'Shift changed'), ('pause', 'Pause'), ('resume', 'Resume'),
                    ('change_fee', 'Change fee'), ('extra_charge', 'Extra charge'),
                    ('discount', 'Discount'), ('refund', 'Refund'), ('write_off', 'Write-off'),
                    ('void_payment', 'Void payment'), ('delete_payment', 'Payment deleted'),
                    ('edit_payment', 'Payment edited'), ('payment_corrected', 'Payment corrected'),
                    ('cancel_invoice', 'Cancel invoice'), ('change_due_dates', 'Change due dates'),
                    ('give_licence', 'Teams licence given'), ('free_licence', 'Teams licence freed'),
                    ('pause_licence', 'Teams licence paused'), ('resume_licence', 'Teams licence back in use'),
                    ('complete', 'Completed'), ('undo_complete', 'Completion undone'),
                    ('change_status', 'Status changed'), ('move_branch', 'Moved branch'),
                    ('change_agent', 'Counselor changed'), ('change_account', 'Payment account changed'),
                    ('change_course', 'Course changed'), ('repeat', 'Repeat seat'), ('edit', 'Enrollment edited'),
                ],
                max_length=20,
            ),
        ),
        migrations.RunPython(prepare_existing_rows, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='paymentchange',
            name='enrollment',
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name='payment_changes', to='lead.enrollment',
            ),
        ),
        migrations.AddConstraint(
            model_name='paymentchange',
            constraint=models.UniqueConstraint(
                condition=models.Q(('status', 'pending')), fields=('payment',),
                name='one_waiting_payment_change',
            ),
        ),
    ]
