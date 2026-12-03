"""Every workspace starts with Cash and eSewa; old payments move onto accounts.

A payment from before accounts gets an account named after its method, in its
lead's workspace. Accounts made only for old methods start switched off, so
they stay on those payments but are not offered for new ones.
"""
from django.db import migrations

METHOD_NAMES = {
    'cash': 'Cash',
    'esewa': 'eSewa',
    'khalti': 'Khalti',
    'bank_transfer': 'Bank Transfer',
    'card': 'Card',
    'connectips': 'ConnectIPS',
}
STARTING = ('Cash', 'eSewa')


def fill(apps, schema_editor):
    Workspace = apps.get_model('workspace', 'Workspace')
    PaymentAccount = apps.get_model('lead', 'PaymentAccount')
    Payment = apps.get_model('lead', 'Payment')

    for workspace_id in Workspace.objects.values_list('id', flat=True):
        for name in STARTING:
            PaymentAccount.objects.get_or_create(workspace_id=workspace_id, name=name)

    old = (
        Payment.objects.filter(account__isnull=True, payment_method__isnull=False)
        .values_list('enrollment__lead__workspace_id', 'payment_method')
        .distinct()
    )
    for workspace_id, method in list(old):
        name = METHOD_NAMES.get(method, method)
        account, _ = PaymentAccount.objects.get_or_create(
            workspace_id=workspace_id, name=name,
            defaults={'is_active': name in STARTING},
        )
        Payment.objects.filter(
            account__isnull=True, payment_method=method,
            enrollment__lead__workspace_id=workspace_id,
        ).update(account=account)


def unfill(apps, schema_editor):
    # Payments made with an account only get back a method, so the old
    # not-null column can return.
    Payment = apps.get_model('lead', 'Payment')
    by_name = {name: method for method, name in METHOD_NAMES.items()}
    for payment in Payment.objects.filter(payment_method__isnull=True).select_related('account'):
        name = payment.account.name if payment.account_id else ''
        payment.payment_method = by_name.get(name, 'bank_transfer')
        payment.save(update_fields=['payment_method'])


class Migration(migrations.Migration):

    dependencies = [
        ('lead', '0051_payment_accounts'),
        ('workspace', '0002_everyone_opens_every_workspace'),
    ]

    operations = [
        migrations.RunPython(fill, unfill),
    ]
