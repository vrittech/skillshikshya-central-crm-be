import django_filters
from django.contrib.auth.models import Group
from apps.account.models import User
from apps.workspace.access import can_open_q


class UserFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')
    email = django_filters.CharFilter(lookup_expr='icontains')
    designation = django_filters.CharFilter(lookup_expr='icontains')
    phone = django_filters.CharFilter(lookup_expr='icontains')
    group = django_filters.ModelChoiceFilter(
        field_name='groups', queryset=Group.objects.all(),
    )
    # ?group__in=1,2 - users in any of these roles, each listed once.
    group__in = django_filters.BaseInFilter(field_name='groups', lookup_expr='in', distinct=True)
    is_active = django_filters.BooleanFilter()
    is_staff = django_filters.BooleanFilter()
    # ?in_workspace=true - people who can open the current workspace (pickers).
    in_workspace = django_filters.BooleanFilter(method='filter_in_workspace')

    # ?can_open=masterclass - people who can open that workspace (moving leads there).
    can_open = django_filters.CharFilter(method='filter_can_open')

    def filter_in_workspace(self, queryset, name, value):
        if value:
            return queryset.filter(can_open_q()).distinct()
        return queryset

    def filter_can_open(self, queryset, name, value):
        from apps.workspace.models import Workspace

        workspace_id = Workspace.objects.filter(slug=value.strip()).values_list('id', flat=True).first()
        if workspace_id is None:
            return queryset.none()
        return queryset.filter(can_open_q(workspace_id)).distinct()

    class Meta:
        model = User
        fields = [
            'name', 'email', 'designation', 'phone',
            'group', 'is_active', 'is_staff',
        ]
