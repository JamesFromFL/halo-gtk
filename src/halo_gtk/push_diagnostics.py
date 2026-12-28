"""Report push startup stages without exposing SDK messages, URLs or credentials."""

import socket
import ssl

import aiohttp

# firebase-messaging 0.4.5 replaces transport failures with generic exceptions
# after retrying. Only these exact messages identify a failed registration step.
_REGISTRATION_STAGES = {
    "Unable to register and check in to gcm": "Google check-in",
    "Unable to establish subscription with Google Cloud Messaging.": "Google registration",
    "Unable to register with fcm": "Firebase installation",
}


def startup_failure(exc: BaseException) -> str:
    """Return only fixed labels and validated HTTP status codes."""
    if isinstance(exc, RuntimeError) and len(exc.args) == 1 and type(exc.args[0]) is str:
        stage = _REGISTRATION_STAGES.get(exc.args[0])
        if stage:
            return stage
    for error in (exc, exc.__cause__):
        if (
            isinstance(error, aiohttp.ClientResponseError)
            and type(error.status) is int
            and 100 <= error.status <= 599
        ):
            return f"HTTP {error.status}"
        if isinstance(error, TimeoutError):
            return "timeout"
        if isinstance(error, (aiohttp.ClientConnectorDNSError, socket.gaierror)):
            return "DNS"
        if isinstance(error, (aiohttp.ClientSSLError, ssl.SSLError)):
            return "TLS"
        if isinstance(error, (aiohttp.ClientConnectionError, OSError)):
            return "network"
    return "unknown"
