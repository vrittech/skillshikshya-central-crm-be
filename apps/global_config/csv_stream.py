"""CSV downloads sent in pieces while they are made, so a large one neither
fills the memory nor keeps the browser waiting for the first byte."""
import csv
from itertools import islice

from django.http import StreamingHttpResponse

# Tells Excel the file is UTF-8, so Nepali text shows.
BYTE_ORDER_MARK = '\ufeff'
ROWS_PER_PIECE = 500
# A cell starting with one of these is run as a formula by Excel and Google Sheets.
FORMULA_STARTS = ('=', '+', '-', '@', '\t', '\r')


def safe_text(value):
    """Text someone typed, as a cell that is never run as a formula."""
    text = '' if value is None else str(value)
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text


class _Echo:
    """A file for csv.writer that hands each line back instead of keeping it."""

    def write(self, line):
        return line


def _pieces(headers, rows):
    writer = csv.writer(_Echo())
    yield BYTE_ORDER_MARK + writer.writerow(headers)
    rows = iter(rows)
    while piece := ''.join(writer.writerow(row) for row in islice(rows, ROWS_PER_PIECE)):
        yield piece


def csv_response(headers, rows, filename):
    """`rows` is read after the view has returned: a queryset behind it must not
    depend on the request's workspace still being set."""
    response = StreamingHttpResponse(_pieces(headers, rows), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response
