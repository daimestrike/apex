class AttributionMiddleware:
    """Сохраняет первое касание: UTM, страницу входа и реферер (BR05)."""

    UTM = ("utm_source", "utm_medium", "utm_campaign")
    # Служебные адреса не заводят сессию: мониторинг и поисковые роботы иначе наполняют таблицу сессий.
    SKIP = ("/crm/", "/api/", "/static/", "/media/", "/healthz", "/robots.txt", "/favicon.ico", "/sitemap.xml", "/payments/webhook/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith(self.SKIP):
            session = request.session
            if "attribution" not in session:
                session["attribution"] = {
                    "landing_url": request.get_full_path()[:500],
                    "referrer": request.META.get("HTTP_REFERER", "")[:500],
                    **{k: request.GET.get(k, "")[:100] for k in self.UTM},
                }
            elif any(request.GET.get(k) for k in self.UTM):
                attribution = dict(session["attribution"])
                attribution.update({k: request.GET.get(k, "")[:100] for k in self.UTM})
                session["attribution"] = attribution
        return self.get_response(request)
