from django.db import migrations, models
import django.db.models.deletion


def fill_enrollment(apps, schema_editor):
    PaymentChange = apps.get_model('lead', 'PaymentChange')
    enrollment = models.Subquery(
        apps.get_model('lead', 'Payment')._base_manager.filter(pk=models.OuterRef('payment_id')).values('enrollment_id')[:1],
    )
    PaymentChange._base_manager.update(enrollment_id=enrollment)


def drop_old_ask_right(apps, schema_editor):
    """Asking now needs lead.change_payment, so lead.add_paymentchange (given in 0090) does nothing.

    Nobody is given the new approve right here: who may approve money is for
    the super admin to choose, on the Roles screen.
    """
    Permission = apps.get_model('auth', 'Permission')
    for right in Permission.objects.filter(content_type__app_label='lead', codename='add_paymentchange'):
        right.group_set.clear()
        right.user_set.clear()


class Migration(migrations.Migration):

    dependencies = [
        ('lead', '0092_sheet_row_edits'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='paymentchange',
            options={'ordering': ['-created_at', '-id'], 'permissions': [('approve_paymentchangerequest', 'Can approve payment corrections')]},
        ),
        migrations.AlterField(
            model_name='enrollmenthistory',
            name='action',
            field=models.CharField(choices=[('confirm', 'Confirm'), ('join_batch', 'Join batch'), ('cancel', 'Cancel'), ('reinstate', 'Reinstate'), ('switch_batch', 'Switch batch'), ('change_shift', 'Shift changed'), ('pause', 'Pause'), ('resume', 'Resume'), ('change_fee', 'Change fee'), ('extra_charge', 'Extra charge'), ('discount', 'Discount'), ('refund', 'Refund'), ('write_off', 'Write-off'), ('void_payment', 'Void payment'), ('delete_payment', 'Payment deleted'), ('edit_payment', 'Payment edited'), ('correct_payment', 'Payment corrected'), ('cancel_invoice', 'Cancel invoice'), ('change_due_dates', 'Change due dates'), ('give_licence', 'Teams licence given'), ('free_licence', 'Teams licence freed'), ('pause_licence', 'Teams licence paused'), ('resume_licence', 'Teams licence back in use'), ('complete', 'Completed'), ('undo_complete', 'Completion undone'), ('change_status', 'Status changed'), ('move_branch', 'Moved branch'), ('change_agent', 'Counselor changed'), ('change_account', 'Payment account changed'), ('change_course', 'Course changed'), ('repeat', 'Repeat seat'), ('edit', 'Enrollment edited')], max_length=20),
        ),
        migrations.AddField(
            model_name='paymentchange',
            name='enrollment',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='payment_changes', to='lead.enrollment'),
        ),
        migrations.RunPython(fill_enrollment, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='paymentchange',
            name='enrollment',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='payment_changes', to='lead.enrollment'),
        ),
        migrations.AddField(
            model_name='paymentchange',
            name='snapshot',
            field=models.JSONField(default=dict),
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
        migrations.RunPython(drop_old_ask_right, migrations.RunPython.noop),
    ]
