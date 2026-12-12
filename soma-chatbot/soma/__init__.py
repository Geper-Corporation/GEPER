"""SOMA's GEPER integration: backend client, file intake, comparison, sessions, web."""

__version__ = "0.2.0"


class SomaError(Exception):
    """A failure with a message that is safe and useful to show the user.

    `code` is a stable identifier an interface can react to (for example by
    offering a sign-in button); `details` carries extra structured data.
    """

    status = 400

    def __init__(self, message, code=None, **details):
        super().__init__(message)
        self.code = code
        self.details = details


class NotFound(SomaError):
    status = 404


class Busy(SomaError):
    status = 409


class Cancelled(SomaError):
    """The user stopped an answer. `partial` holds the text produced so far."""

    status = 409

    def __init__(self, message="Stopped.", partial=""):
        super().__init__(message, code="stopped")
        self.partial = partial
