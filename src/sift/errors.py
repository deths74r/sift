"""Domain exceptions and stable error codes for Sift."""

from __future__ import annotations

from typing import Any


class ErrorCode:
    VALIDATION_ERROR = "VALIDATION_ERROR"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    AUTHORIZATION_ERROR = "AUTHORIZATION_ERROR"
    WORKSPACE_ISOLATION_ERROR = "WORKSPACE_ISOLATION_ERROR"
    SEALED_REVIEW_ERROR = "SEALED_REVIEW_ERROR"
    LEASE_CONFLICT = "LEASE_CONFLICT"
    TASK_CLAIM_CONFLICT = "TASK_CLAIM_CONFLICT"
    DISPATCH_DISABLED = "DISPATCH_DISABLED"
    DISPATCH_POLICY_ERROR = "DISPATCH_POLICY_ERROR"
    RECURSIVE_DELEGATION_ERROR = "RECURSIVE_DELEGATION_ERROR"
    RATE_LIMIT_ERROR = "RATE_LIMIT_ERROR"
    MODEL_VALIDATION_ERROR = "MODEL_VALIDATION_ERROR"
    WORKTREE_ERROR = "WORKTREE_ERROR"
    DATABASE_ERROR = "DATABASE_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class SiftError(Exception):
    """Structured domain error serialized directly into MCP/CLI responses."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": self.details,
        }
