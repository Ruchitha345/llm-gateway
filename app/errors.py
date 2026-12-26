"""OpenAI-style error bodies, so clients written for OpenAI parse our errors unchanged."""

from __future__ import annotations

from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.error_type = error_type
        self.headers = headers or {}


def error_response(err: ApiError) -> JSONResponse:
    body = {
        "error": {
            "message": err.message,
            "type": err.error_type,
            "param": None,
            "code": err.code,
        }
    }
    return JSONResponse(body, status_code=err.status, headers=err.headers)
