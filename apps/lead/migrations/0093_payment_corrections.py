from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def fill(apps, schema_editor):
    """Give the edits made before this their enrollment, and the waiting ones a
    snapshot of the payment as it is, unless what they change moved since."""
    PaymentChange = apps.get_model('lead', 'PaymentChange')
    for change in PaymentChange.objects.select_related('payment'):
        payment = change.payment
        change.enrollment_id = payment.enrollment_id
        if change.status == 'pending':
            change.snapshot = {
                'status': payment.status,
                'amount': str(payment.amount),
                'payment_date': payment.payment_date.isoformat(),
                'account': payment.account_id,
                'transaction_reference': payment.transaction_reference or None,
                'notes': payment.notes or None,
                **{field: old for field, old in change.before.items() if field != 'account_name'},
            }
        change.save(update_fields=['enrollment', 'snapshot'])


def drop_ask_right(apps, schema_editor):
    """lead.add_paymentchange is no longer checked: asking goes with lead.change_payment."""
    Permission = apps.get_model('auth', 'Permission')
    for right in Permission.objects.filter(content_type__app_label='lead', codename='add_paymentchange'):
        right.group_set.clear()
        right.user_set.clear()


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('lead', '0092_sheet_row_edits'),
    ]

    operations = [
        migrations.AddField(
            model_name='paymentchange',
            name='enrollment',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='payment_changes', to='lead.enrollment'),
        ),
        migrations.AddField(
            model_name='paymentchange',
            name='snapshot',
            field=models.JSONField(default=dict),
        ),
        migrations.RunPython(fill, migrations.RunPython.noop),
        migrations.RunPython(drop_ask_right, migrations.RunPython.noop),
        # Check the filled rows now: a table with checks still waiting can't be altered.
        migrations.RunSQL('SET CONSTRAINTS ALL IMMEDIATE', migrations.RunSQL.noop),
        migrations.AlterModelOptions(
            name='paymentchange',
            options={'ordering': ['-created_at', '-id'], 'permissions': [('approve_paymentchangerequest', 'Can approve and reject payment corrections')]},
        ),
        migrations.AlterField(
            model_name='enrollmenthistory',
            name='action',
            field=models.CharField(choices=[('confirm', 'Confirm'), ('join_batch', 'Join batch'), ('cancel', 'Cancel'), ('reinstate', 'Reinstate'), ('switch_batch', 'Switch batch'), ('change_shift', 'Shift changed'), ('pause', 'Pause'), ('resume', 'Resume'), ('change_fee', 'Change fee'), ('extra_charge', 'Extra charge'), ('discount', 'Discount'), ('refund', 'Refund'), ('write_off', 'Write-off'), ('void_payment', 'Void payment'), ('delete_payment', 'Payment deleted'), ('edit_payment', 'Payment edited'), ('correct_payment', 'Payment corrected'), ('cancel_invoice', 'Cancel invoice'), ('change_due_dates', 'Change due dates'), ('give_licence', 'Teams licence given'), ('free_licence', 'Teams licence freed'), ('pause_licence', 'Teams licence paused'), ('resume_licence', 'Teams licence back in use'), ('complete', 'Completed'), ('undo_complete', 'Completion undone'), ('change_status', 'Status changed'), ('move_branch', 'Moved branch'), ('change_agent', 'Counselor changed'), ('change_account', 'Payment account changed'), ('change_course', 'Course changed'), ('repeat', 'Repeat seat'), ('edit', 'Enrollment edited')], max_length=20),
        ),
        migrations.AlterField(
            model_name='paymentchange',
            name='enrollment',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='payment_changes', to='lead.enrollment'),
        ),
        migrations.AlterField(
            model_name='paymentchange',
            name='payment',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='changes', to='lead.payment'),
        ),
        migrations.AlterField(
            model_name='paymentchange',
            name='status',
            field=models.CharField(choices=[('pending', 'Waiting for approval'), ('approved', 'Approved'), ('rejected', 'Rejected'), ('cancelled', 'Withdrawn'), ('outdated', 'Outdated')], default='pending', max_length=10),
        ),
        migrations.AddConstraint(
            model_name='paymentchange',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'pending')), fields=('payment',), name='one_waiting_change_per_payment'),
        ),
    ]
