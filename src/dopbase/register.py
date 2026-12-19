"""``import dopbase.register``: loads the secrets into os.environ before the app's own imports.

Put it first in the entry file. If the secrets can't be loaded, the process
exits with status 1 instead of starting without them.
"""

from dopbase._environ.loader import load_into_environ

load_into_environ()
