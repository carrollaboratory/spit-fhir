class ConfigError(Exception):
    """Raised when the application config is invalid or incomplete."""


class PayloadDecodeError(Exception):
    """Raised when a row's resource payload can't be parsed as JSON."""

    def __init__(self, table: str, row_id, raw, cause: Exception):
        super().__init__(f"Row '{row_id}' from '{table}' is not valid JSON: {cause}")
        self.table = table
        self.row_id = row_id
        self.raw = raw
        self.cause = cause


class FhirValidationError(Exception):
    """Raised when a FHIR resource fails validation.

    Consumers raise this instead of exiting the process, so callers (CLI,
    Airflow task, etc.) can decide whether to stop, log-and-continue, or
    quarantine the offending resource.

    Beyond the message it carries what a report needs (see report.py):
    `issues` (structured, with locations in the resource), the validated
    `resource` itself, and its ids. `errors` keeps pydantic's raw errors.
    """

    def __init__(
        self,
        message: str,
        resource_type: str = "Unknown",
        errors=None,
        issues=None,
        resource: dict | None = None,
        dropped_keys: list[str] | None = None,
        source: str | None = None,
        row_id=None,
    ):
        super().__init__(message)
        self.resource_type = resource_type
        self.errors = errors or []
        self.issues = issues or []
        self.resource = resource
        self.dropped_keys = dropped_keys or []
        self.source = source
        self.row_id = row_id

    @property
    def resource_id(self):
        if isinstance(self.resource, dict) and self.resource.get("id"):
            return self.resource["id"]
        return self.row_id
