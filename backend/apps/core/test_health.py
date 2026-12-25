import time
from unittest.mock import patch

from django.db import OperationalError
from django.test import SimpleTestCase, override_settings
from psycopg_pool import PoolTimeout, TooManyRequests

from apps.core.exceptions import exception_handler
from apps.matchmaking.tasks import run_matcher


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class HealthTests(SimpleTestCase):
    @patch("apps.matchmaking.services.run_matcher")
    def test_only_successful_ticks_refresh_health(self, matcher):
        path = "/api/health/worker/"
        matcher.return_value = {"skipped": "locked"}
        run_matcher()
        self.assertEqual(self.client.get(path).status_code, 503)
        matcher.return_value = {"queued": 0}
        run_matcher()
        self.assertEqual(self.client.get(path).status_code, 200)
        with patch("apps.core.views.time.time", return_value=time.time() + 20):
            self.assertEqual(self.client.get(path).status_code, 503)

    def test_db_pool_overload_is_retryable(self):
        for cause in [PoolTimeout(), TooManyRequests()]:
            exc = OperationalError()
            exc.__cause__ = cause
            response = exception_handler(exc, {})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers["Retry-After"], "2")
