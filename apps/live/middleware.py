from apps.live.events import flush_batch, start_batch


class LiveMiddleware:
    """API requests announce what they changed once, after the response is ready."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith('/api/'):
            return self.get_response(request)
        token = start_batch(request.META.get('HTTP_X_LIVE_TAB'))
        try:
            return self.get_response(request)
        finally:
            flush_batch(token)
