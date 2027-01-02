# Consolidated payment-correction workflow migration.

import apps.workspace.context
from django.contrib.auth.management import create_permissions
from django.db import migrations, models
import django.db.models.deletion


def backfill_changes(apps, schema_editor):
    Change = apps.get_model('lead', 'PaymentChange')
    changes = Change.objects.select_related(
        'payment__enrollment__course', 'payment__enrollment__lead',
    )
    for change in changes.iterator():
        payment = change.payment
        enrollment = payment.enrollment
        lead = enrollment.lead
        change.workspace_id = enrollment.course.workspace_id
        change.payment_snapshot = {
            'payment': payment.pk,
            'enrollment': enrollment.pk,
            'lead': lead.pk,
            'lead_name': lead.full_name,
            'course_name': enrollment.course.name,
            'payment_amount': str(payment.amount),
            'payment_status': payment.status,
        }
        change.save(update_fields=['workspace', 'payment_snapshot'])


def configure_approver_right(apps, schema_editor):
    app_config = apps.get_app_config('lead')
    app_config.models_module = True
    create_permissions(app_config, apps=apps, verbosity=0)
    app_config.models_module = None

    Permission = apps.get_model('auth', 'Permission')
    Group = apps.get_model('auth', 'Group')
    old_right = Permission.objects.filter(
        content_type__app_label='lead', codename='add_paymentchange',
    ).first()
    if old_right:
        old_right.group_set.clear()
    approver_right = Permission.objects.get(
        content_type__app_label='lead', codename='approve_paymentchangerequest',
    )
    for group in Group.objects.filter(name__in=('Accountant', 'Branch Manager')):
        group.permissions.add(approver_right)


class Migration(migrations.Migration):

    dependencies = [
        ('workspace', '0002_everyone_opens_every_workspace'),
        ('lead', '0090_payment_changes'),
    ]

    operations = [
        migrations.AddField(
            model_name='paymentchange',
            name='payment_snapshot',
            field=models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name='paymentchange',
            name='workspace',
            field=models.ForeignKey(
                null=True,
                editable=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='+',
                to='workspace.workspace',
            ),
        ),
        migrations.RunPython(backfill_changes, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='paymentchange',
            name='workspace',
            field=models.ForeignKey(
                default=apps.workspace.context.workspace_for_new_row,
                editable=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='+',
                to='workspace.workspace',
            ),
        ),
        migrations.AlterField(
            model_name='paymentchange',
            name='payment',
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='changes',
                to='lead.payment',
            ),
        ),
        migrations.AlterField(
            model_name='paymentchange',
            name='status',
            field=models.CharField(
                choices=[
                    ('pending', 'Waiting for approval'),
                    ('approved', 'Approved'),
                    ('rejected', 'Rejected'),
                    ('cancelled', 'Cancelled'),
                    ('outdated', 'Outdated'),
                ],
                default='pending',
                max_length=10,
            ),
        ),
        migrations.AlterModelOptions(
            name='paymentchange',
            options={
                'db_table': 'payment_changes',
                'ordering': ['-created_at', '-id'],
                'permissions': [
                    (
                        'approve_paymentchangerequest',
                        'Can approve or reject payment correction requests',
                    ),
                ],
            },
        ),
        migrations.RunPython(configure_approver_right, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='enrollmenthistory',
            name='action',
            field=models.CharField(
                choices=[
                    ('confirm', 'Confirm'),
                    ('join_batch', 'Join batch'),
                    ('cancel', 'Cancel'),
                    ('reinstate', 'Reinstate'),
                    ('switch_batch', 'Switch batch'),
                    ('change_shift', 'Shift changed'),
                    ('pause', 'Pause'),
                    ('resume', 'Resume'),
                    ('change_fee', 'Change fee'),
                    ('extra_charge', 'Extra charge'),
                    ('discount', 'Discount'),
                    ('refund', 'Refund'),
                    ('write_off', 'Write-off'),
                    ('void_payment', 'Void payment'),
                    ('delete_payment', 'Payment deleted'),
                    ('edit_payment', 'Payment corrected'),
                    ('cancel_invoice', 'Cancel invoice'),
                    ('change_due_dates', 'Change due dates'),
                    ('give_licence', 'Teams licence given'),
                    ('free_licence', 'Teams licence freed'),
                    ('pause_licence', 'Teams licence paused'),
                    ('resume_licence', 'Teams licence back in use'),
                    ('complete', 'Completed'),
                    ('undo_complete', 'Completion undone'),
                    ('change_status', 'Status changed'),
                    ('move_branch', 'Moved branch'),
                    ('change_agent', 'Counselor changed'),
                    ('change_account', 'Payment account changed'),
                    ('change_course', 'Course changed'),
                    ('repeat', 'Repeat seat'),
                    ('edit', 'Enrollment edited'),
                ],
                max_length=20,
            ),
        ),
    ]
