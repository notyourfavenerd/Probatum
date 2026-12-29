"""Plain-language wording for request validation errors shown to people."""

FIELD_NAMES = {"email": "Your email address", "password": "Your password",
               "new_password": "Your new password", "current_password": "Your current password"}


def plain_message(error: dict) -> str:
    """Reword a Pydantic error. Never includes the rejected input."""
    location = error.get("loc") or ()
    field = str(location[-1]) if location else ""
    name = FIELD_NAMES.get(field) or field.replace("_", " ").capitalize() or "This field"
    kind, limits = error.get("type"), error.get("ctx") or {}
    if field == "email" and kind in ("string_too_short", "string_too_long"):
        return "Enter a valid email address"
    if kind == "missing":
        return f"{name} is required"
    if kind == "string_too_short":
        minimum = limits.get("min_length", 1)
        return f"{name} can't be empty" if minimum == 1 else f"{name} needs at least {minimum} characters"
    if kind == "string_too_long":
        return f"{name} can be no longer than {limits.get('max_length')} characters"
    if kind == "string_pattern_mismatch" and limits.get("pattern") == r"\S":
        return f"{name} can't be blank"
    return str(error.get("msg", "invalid input"))
