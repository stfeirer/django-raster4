"""
Settings for django-raster tests.
"""
import os

SECRET_KEY = 'testkey'

INSTALLED_APPS = (
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.postgres',
    'django.contrib.gis',

    'raster',

    # RasterLayer subclasses for the subclass-signal and time-series tests.
    'tests.nginxapp',
    'tests.tsapp',
)

RASTER_TIMESERIES_MODEL = 'tsapp.MixinLayer'

# The views in raster.urls refuse every request unless these are set
# (raster.permissions); tests/test_permissions.py covers the refusals.
RASTER_TILE_PERMISSION_CLASSES = ['raster.permissions.AllowAny']
RASTER_JSON_DATA_PERMISSION_CLASSES = ['raster.permissions.AllowAny']
RASTER_LEGEND_PERMISSION_CLASSES = ['raster.permissions.AllowAny']
RASTER_EXPORT_PERMISSION_CLASSES = ['raster.permissions.AllowAny']
RASTER_DISCOVERY_PERMISSION_CLASSES = ['raster.permissions.AllowAny']

DATABASES = {
    'default': {
        'ENGINE': 'django.contrib.gis.db.backends.postgis',
        'USER': os.environ.get('DB_USER', 'postgres'),
        'HOST': os.environ.get('DB_HOST', 'localhost'),
        'NAME': os.environ.get('DB_NAME', 'postgres'),
        'PASSWORD': os.environ.get('DB_PASSWORD', ''),
        'PORT': os.environ.get('DB_PORT', '5432')
    }
}

MIDDLEWARE = [
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
]

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'django.template.context_processors.request',
            ],
        },
    },
]

ROOT_URLCONF = 'raster.urls'

# The default since Django 5.0 (made explicit when Django 4.2 was supported).
USE_TZ = True

# RASTER_USE_CELERY=0 in the environment runs the suite with synchronous
# parsing (the core-only test cell, which has no celery installed).
RASTER_USE_CELERY = os.environ.get('RASTER_USE_CELERY', '1') == '1'

CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True

DEFAULT_AUTO_FIELD = 'django.db.models.AutoField'
