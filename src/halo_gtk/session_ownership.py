"""Admission and ownership checks shared by account-specific work."""

import threading


class SessionSupersededError(RuntimeError):
    """Raised when a newer login or logout invalidates session work."""


class SignInAttempt:
    """Dismissal is allowed up to admission of the final keyring write."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._committing = False

    def cancel(self) -> bool:
        with self._lock:
            if self._committing:
                return False
            self._cancelled = True
            return True

    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def admit(self) -> bool:
        with self._lock:
            if self._cancelled:
                return False
            self._committing = True
            return True


def owns_generation(owner, active_generation, candidate, generation):
    """Call under the session lock with the current owner and publication generation."""
    return (
        generation is not None
        and candidate is not None
        and owner is candidate
        and active_generation == generation
        and candidate._published_generation == generation
    )
