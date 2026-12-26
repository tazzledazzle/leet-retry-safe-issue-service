"""Domain errors. Each carries the HTTP status and code the API reports."""


class ServiceError(Exception):
    status = 500
    code = "internal"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class Invalid(ServiceError):
    status, code = 400, "invalid_request"


class Forbidden(ServiceError):
    status, code = 403, "forbidden"


class NotFound(ServiceError):
    status, code = 404, "not_found"


class InvalidTransition(ServiceError):
    status, code = 409, "invalid_transition"


class NotDone(ServiceError):
    status, code = 409, "not_done"


class VersionConflict(ServiceError):
    status, code = 412, "version_conflict"


class KeyReused(ServiceError):
    status, code = 422, "idempotency_key_reused"


class Unavailable(ServiceError):
    status, code = 503, "unavailable"
