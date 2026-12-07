"""Search that finds a phone number however it was typed or saved.

"980029", "980-029" and "+977 980 029" all find a lead saved as
"9779800290000" or "980-0290000": when the search is only a number, phone
fields are also compared by their digits, without a leading 977.
"""
import re

from django.db.models import CharField, F, Func, Q, Value
from rest_framework import filters

# Fields (the last part of a search field) that hold phone numbers.
PHONE_FIELDS = {'phone', 'secondary_phone', 'guardian_phone', 'phone_number'}
LOOKS_LIKE_A_NUMBER = re.compile(r'\+?[\d\s\-().]+')
# Fewer digits than this would match nearly every number.
MIN_DIGITS = 3


def number_digits(text):
    """The digits to look for: '+977 980-029' → '980029'."""
    text = (text or '').strip()
    digits = re.sub(r'\D', '', text)
    if text.startswith('+977'):
        return digits[3:]
    if digits.startswith('00977'):
        return digits[5:]
    if len(digits) > 10 and digits.startswith('977'):
        return digits[3:]
    return digits


def digits_of(field):
    return Func(
        F(field), Value('[^0-9]'), Value(''), Value('g'),
        function='REGEXP_REPLACE', output_field=CharField(),
    )


class SearchFilter(filters.SearchFilter):
    def filter_queryset(self, request, queryset, view):
        found = super().filter_queryset(request, queryset, view)
        fields = [
            f.lstrip('^=@$') for f in (self.get_search_fields(view, request) or [])
            if f.lstrip('^=@$').split('__')[-1] in PHONE_FIELDS
        ]
        text = ' '.join(self.get_search_terms(request))
        if not fields or not LOOKS_LIKE_A_NUMBER.fullmatch(text):
            return found
        digits = number_digits(text)
        if len(digits) < MIN_DIGITS:
            return found
        names = {f'_search_digits_{i}': digits_of(field) for i, field in enumerate(fields)}
        match = Q()
        for name in names:
            match |= Q(**{f'{name}__contains': digits})
        by_digits = queryset.annotate(**names).filter(match).values('pk')
        return queryset.filter(Q(pk__in=found.values('pk')) | Q(pk__in=by_digits))
