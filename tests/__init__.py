import os
import sys

# Settings for the test suite. The celery app, when celery is installed, is
# set up by tests/testproj/celery.py.
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'tests.testproj.settings')

sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
