"""Standalone, versioned agent outcome contract. No execution or scheduling."""
from dataclasses import dataclass
from enum import Enum
import json
import math


class ResultStatus(str, Enum):
    SUCCESS = "success"
    PARTIAL = "partial"
    ERROR = "error"
    RETRY = "retry"
    WAIT = "wait"
    BLOCKED = "blocked"
    NEEDS_APPROVAL = "needs_approval"


def _json_value(value, depth=0):
    if depth > 32:
        raise ValueError("data nesting too deep")
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _json_value(item, depth + 1)
        return
    if type(value) is dict and all(type(k) is str for k in value):
        for item in value.values():
            _json_value(item, depth + 1)
        return
    raise ValueError("data must be JSON-compatible")


@dataclass(frozen=True)
class AgentResult:
    status: ResultStatus
    message: str = ""
    data: object = None
    attempt: int = 1
    max_attempts: int = 1
    retry_after_seconds: int | None = None
    schema_version: int = 1

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("unsupported schema version")
        if not isinstance(self.status, ResultStatus):
            raise ValueError("status must be ResultStatus")
        if type(self.message) is not str:
            raise ValueError("message must be a string")
        if (type(self.attempt) is not int or type(self.max_attempts) is not int
                or not 1 <= self.attempt <= self.max_attempts <= 100):
            raise ValueError("invalid attempt bounds")
        if self.retry_after_seconds is not None:
            if (self.status is not ResultStatus.RETRY
                    or type(self.retry_after_seconds) is not int
                    or not 0 <= self.retry_after_seconds <= 86400):
                raise ValueError("invalid retry delay")
        _json_value(self.data)
        # Detach from caller-owned mutable objects.
        object.__setattr__(self, "data", json.loads(json.dumps(self.data, allow_nan=False)))

    @property
    def is_success(self):
        return self.status is ResultStatus.SUCCESS

    @property
    def can_retry(self):
        return self.status is ResultStatus.RETRY and self.attempt < self.max_attempts

    def to_dict(self):
        _json_value(self.data)
        return {
            "schema_version": self.schema_version,
            "status": self.status.value,
            "message": self.message,
            "data": json.loads(json.dumps(self.data, allow_nan=False)),
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "retry_after_seconds": self.retry_after_seconds,
        }

    @classmethod
    def from_dict(cls, value):
        fields = {"schema_version", "status", "message", "data", "attempt",
                  "max_attempts", "retry_after_seconds"}
        if type(value) is not dict or set(value) != fields:
            raise ValueError("invalid result fields")
        if type(value["status"]) is not str:
            raise ValueError("invalid status")
        try:
            status = ResultStatus(value["status"])
        except ValueError:
            raise ValueError("invalid status") from None
        return cls(**{**value, "status": status})
