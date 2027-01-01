"""Forward a single desktop-provided focus request to the GTK window."""


def notification_token(notification):
    getter = getattr(notification, "get_activation_token", None)
    if callable(getter):
        try:
            token = getter()
        except Exception:
            return None
        if isinstance(token, str):
            return token
    return None


def activate(app, token=None):
    if not isinstance(token, str) or not 0 < len(token) <= 4096:
        app.activate()
        return
    app._activation_token = token
    try:
        app.activate()
    finally:
        app._activation_token = None
