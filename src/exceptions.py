"""Исключения проекта."""

from typing import Any


class SkipStreamIterationException(Exception):
    pass


class RpcError(Exception):
    """Raised when the server returns a JSON-RPC error or the call cannot be completed."""

    def __init__(self, message: str, *, code: int | None = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data
