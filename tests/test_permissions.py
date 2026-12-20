"""
Access to the views in raster.urls: refused (403) unless the project names
permission classes for the view's capability (raster.permissions).
"""
import json

from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

ALLOW = 'raster.permissions.AllowAny'
AUTHENTICATED = 'raster.permissions.IsAuthenticated'
STAFF = 'raster.permissions.IsAdminUser'
SETTINGS = {
    'tiles': 'RASTER_TILE_PERMISSION_CLASSES',
    'json_data': 'RASTER_JSON_DATA_PERMISSION_CLASSES',
    'legends': 'RASTER_LEGEND_PERMISSION_CLASSES',
    'export': 'RASTER_EXPORT_PERMISSION_CLASSES',
}
UNSET = {name: None for name in SETTINGS.values()}

# Every route in raster.urls, with the capability it needs and whether its
# errors are JSON. Parameters are deliberately invalid: the check comes first.
ROUTES = [
    ('tms', {'layer': '1', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'png'}, 'tiles', False),
    ('tms', {'layer': 'name.tif', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'tif'}, 'tiles', False),
    ('algebra', {'z': 1, 'x': 0, 'y': 0, 'frmt': 'png'}, 'tiles', False),
    ('pixel', {'xcoord': '1', 'ycoord': '2'}, 'json_data', False),
    ('legend', {}, 'legends', False),
    ('legend-detail', {'legend_id': '1'}, 'legends', False),
    ('export', {}, 'export', False),
    ('timeseries-tiles', {'datavar': 'v', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'png'}, 'tiles', True),
    ('timeseries-rgb', {'datavar': 'v', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'png'}, 'tiles', True),
    ('timeseries-dates', {'datavar': 'v'}, 'json_data', True),
    ('timeseries-pixel', {'datavar': 'v', 'xcoord': '1', 'ycoord': '2'}, 'json_data', True),
]


class DenyByDefaultTests(SimpleTestCase):
    """SimpleTestCase: a refused request must not reach the database."""

    def assertRefused(self, response, is_json):
        self.assertEqual(response.status_code, 403)
        if is_json:
            self.assertEqual(json.loads(response.content), {'error': 'Permission denied.'})

    def test_every_route_is_refused_without_settings(self):
        for value in (None, [], ()):
            with self.settings(**{name: value for name in SETTINGS.values()}):
                for name, kwargs, _, is_json in ROUTES:
                    with self.subTest(route=name, value=value):
                        self.assertRefused(self.client.get(reverse(name, kwargs=kwargs) + '?date=bad'), is_json)

    def test_settings_absent_altogether(self):
        from django.conf import settings
        with self.settings():
            # Inside an override, del hides the setting until it ends.
            for name in SETTINGS.values():
                if hasattr(settings, name):
                    delattr(settings, name)
                self.assertFalse(hasattr(settings, name))
            for name, kwargs, _, is_json in ROUTES:
                with self.subTest(route=name):
                    self.assertRefused(self.client.get(reverse(name, kwargs=kwargs)), is_json)

    def test_each_capability_has_its_own_setting(self):
        for capability, setting in SETTINGS.items():
            with self.settings(**dict(UNSET, **{setting: [ALLOW]})):
                for name, kwargs, needed, is_json in ROUTES:
                    if needed == capability:
                        continue
                    with self.subTest(allowed=capability, route=name):
                        self.assertRefused(self.client.get(reverse(name, kwargs=kwargs)), is_json)

    def test_bad_settings(self):
        for value in ('raster.permissions.AllowAny', ['no.such.Class'], 'x'):
            with self.subTest(value=value), self.settings(RASTER_TILE_PERMISSION_CLASSES=value):
                with self.assertRaises(ImproperlyConfigured):
                    self.client.get(reverse('timeseries-tiles', kwargs=ROUTES[7][1]))

    def test_tests_settings_allow_everything(self):
        # The suite's settings name AllowAny for every capability, so the
        # other test modules exercise the views themselves.
        from django.conf import settings
        for name in SETTINGS.values():
            self.assertEqual(getattr(settings, name), [ALLOW])


class AllowedTests(TestCase):

    def setUp(self):
        self.user = get_user_model().objects.create_user('u', password='p')

    def test_allowed_requests_reach_the_view(self):
        # Allowed: the view answers (404/400 for these invalid requests), not 403.
        with self.settings(**{name: [ALLOW] for name in SETTINGS.values()}):
            for name, kwargs, _, _ in ROUTES:
                with self.subTest(route=name):
                    self.assertNotEqual(self.client.get(reverse(name, kwargs=kwargs) + '?date=bad').status_code,
                                        403)

    def test_classes_are_combined_with_and(self):
        url = reverse('timeseries-dates', kwargs={'datavar': 'v'})
        with self.settings(RASTER_JSON_DATA_PERMISSION_CLASSES=[AUTHENTICATED]):
            self.assertEqual(self.client.get(url).status_code, 403)
            self.client.force_login(self.user)
            self.assertEqual(self.client.get(url).status_code, 200)
        with self.settings(RASTER_JSON_DATA_PERMISSION_CLASSES=[AUTHENTICATED, STAFF]):
            self.assertEqual(self.client.get(url).status_code, 403)
            self.user.is_staff = True
            self.user.save()
            self.assertEqual(self.client.get(url).status_code, 200)

    @override_settings(RASTER_JSON_DATA_PERMISSION_CLASSES=['tests.test_permissions.ViewRecorder'])
    def test_classes_get_the_request_and_the_view(self):
        ViewRecorder.seen = []
        self.client.get(reverse('timeseries-dates', kwargs={'datavar': 'v'}))
        self.client.get(reverse('pixel', kwargs={'xcoord': '1', 'ycoord': '2'}))
        self.assertEqual([type(view).__name__ for _, view in ViewRecorder.seen],
                         ['TimeSeriesDatesView', 'AlgebraView'])
        self.assertTrue(all(request.method == 'GET' for request, _ in ViewRecorder.seen))


class ViewRecorder:
    seen = []

    def has_permission(self, request, view):
        ViewRecorder.seen.append((request, view))
        return True
