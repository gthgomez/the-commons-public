"""Typed, safe errors shared by the local API and its tests."""

from __future__ import annotations


class GuiError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400, details=None):
        self.code = code
        self.message = message
        self.status = status
        self.details = details
        super().__init__(message)

    def payload(self):
        body = {"error": {"code": self.code, "message": self.message}}
        if self.details is not None:
            body["error"]["details"] = self.details
        return body


def not_found(what="record"):
    return GuiError("NOT_FOUND", f"The requested {what} was not found.", status=404)


def conflict(code, message):
    return GuiError(code, message, status=409)
