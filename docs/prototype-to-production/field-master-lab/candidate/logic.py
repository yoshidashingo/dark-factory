def reconcile(current, observed):
    """Return the sorted master and IDs requiring review without changing inputs."""
    old, new = set(current), set(observed)
    return {"master": sorted(old | new), "review": sorted(old - new)}
