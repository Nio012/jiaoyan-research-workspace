"""Research-only portfolio notes. This module deliberately contains no broker/order API."""


def validate_exposure(value: float) -> float:
    return max(0.0, min(1.0, value))
