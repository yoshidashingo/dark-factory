def reconcile(current, observed):
    """Return sorted unique observed IDs; missing current IDs are dropped."""
    return sorted(set(observed))
