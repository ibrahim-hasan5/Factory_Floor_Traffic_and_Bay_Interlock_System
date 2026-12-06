"""API response envelope helpers and the DRF exception boundary."""

from __future__ import annotations

from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from apps.common.exceptions import DomainError


def ok(data=None, *, meta=None, http_status=status.HTTP_200_OK) -> Response:
    body = {"data": data}
    if meta is not None:
        body["meta"] = meta
    return Response(body, status=http_status)


def error_body(code: str, message: str, details=None) -> dict:
    return {"error": {"code": code, "message": message, "details": details or {}}}


def api_exception_handler(exc, context):
    if isinstance(exc, DomainError):
        return Response(
            error_body(exc.code, exc.message, exc.details),
            status=exc.status_code,
        )

    response = drf_exception_handler(exc, context)
    if response is not None:
        detail = response.data
        if isinstance(detail, dict) and "detail" in detail and len(detail) == 1:
            message = str(detail["detail"])
            details = {}
        else:
            message = "Request validation failed."
            details = detail
        code = "VALIDATION_ERROR"
        if response.status_code == status.HTTP_404_NOT_FOUND:
            code = "NOT_FOUND"
        elif response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
            code = "METHOD_NOT_ALLOWED"
        response.data = error_body(code, message, details)
        return response

    if isinstance(exc, APIException):  # pragma: no cover - defensive
        return Response(
            error_body("API_ERROR", str(exc.detail)),
            status=exc.status_code,
        )
    return None
