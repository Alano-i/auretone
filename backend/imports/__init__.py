"""External playlist import, iTunes/Apple matching, and Netease/QQ charts."""

from __future__ import annotations


class ImportServiceError(Exception):
    """Structured error returned to REST API clients as {ok:false, error:{code, message}}."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
