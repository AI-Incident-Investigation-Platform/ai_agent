POOL_SIZE = 20
POOL_TIMEOUT_MS = 250


def checkout_timeout(fault_enabled: bool) -> float:
    if fault_enabled:
        return POOL_TIMEOUT_MS / 1_000_000
    return POOL_TIMEOUT_MS / 1_000
