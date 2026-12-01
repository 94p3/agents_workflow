"""Internal modular package for quality-harness (re-exported via harness/harness.py)."""

_FACADE_MOD = None


def register_facade(module):
    """Register the public harness.py facade so monkeypatches in tests apply across submodules."""
    global _FACADE_MOD
    if getattr(module, '__name__', None) == 'harness' or _FACADE_MOD is None:
        _FACADE_MOD = module


def rt(name, fallback):
    """Resolve a configurable constant or function through the registered facade when present."""
    if _FACADE_MOD is not None and hasattr(_FACADE_MOD, name):
        return getattr(_FACADE_MOD, name)
    return fallback
