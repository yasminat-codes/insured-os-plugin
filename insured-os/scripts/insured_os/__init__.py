"""Insured OS helper scripts (standard library only, Python 3.9+)."""

import sys as _sys

# Never leave compiled files (__pycache__) in the plugin folder, whoever imports this package: the launcher runs
# Python with -B, but a direct import (a test, a one-off command, a model running python -c) would otherwise write
# them for every module, and the plugin gate refuses a plugin that has them. Python writes this file's own cache
# before it runs, so that one is removed here.
_sys.dont_write_bytecode = True


def _drop_own_cache():
    try:
        import importlib.util
        import os
        cached = importlib.util.cache_from_source(__file__)
        if os.path.isfile(cached):
            os.remove(cached)
        folder = os.path.dirname(cached)
        if os.path.isdir(folder) and not os.listdir(folder):
            os.rmdir(folder)
    except (OSError, NotImplementedError, ValueError):
        pass


_drop_own_cache()

__version__ = "0.2.3"
