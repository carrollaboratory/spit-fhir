from typing import Any

from fhir.resources.R4B import get_fhir_model_class
from pydantic import ValidationError

from ..exceptions import FhirValidationError
from ..issues import (
    fhirpath,
    issues_from_pydantic,
    null_issues,
    scrub_map,
    short_json,
    to_original,
)
from .resource_consumer import ResourceConsumer
from .utils import scrub_empty


class ValidateResourceBasic(ResourceConsumer):
    """Validates basic conformance to the FHIR spec using fhir.resources.

    This won't catch NCPI IG-specific errors -- see ValidateAgainstIG for
    that. It's fast enough to act as a sanity check on every resource before
    the (slower, network-bound) IG validation step or the Dewrangle load.

    Empty strings are dropped before validation (with a note in the report);
    nulls are errors, since FHIR JSON forbids them. Issues point at the
    resource as stored, not at the cleaned copy that was validated.
    """

    source = "basic FHIR (R4B) validation"

    def __call__(self, template_name: str, resource: str, payload: dict[str, Any]):
        resource_type = payload.get("resourceType")
        if not resource_type:
            raise FhirValidationError(
                f"No resourceType found in resource from '{template_name}'",
                resource_type=template_name,
                resource=payload,
                source=self.source,
            )

        dropped_keys: list[str] = []
        scrub_empty(payload, dropped_keys=dropped_keys)
        cleaned_payload, mapping = scrub_map(payload)
        cleaned_payload = cleaned_payload or {}

        try:
            fhir_class = get_fhir_model_class(resource_type)
        except ValueError as e:
            raise FhirValidationError(
                f"'{resource_type}' is not an R4B resource type",
                resource_type=resource_type,
                resource=payload,
                source=self.source,
            ) from e

        issues = null_issues(payload)
        errors: list = []
        try:
            fhir_class(**cleaned_payload)
        except ValidationError as e:
            errors = e.errors()
            for issue in issues_from_pydantic(errors, fhir_class):
                issue.path = to_original(issue.path, mapping)
                issues.append(issue)

        if not issues:
            return

        lines = []
        for issue in issues:
            line = f"{fhirpath(resource_type, issue.path)}: {issue.message}"
            if issue.has_value and issue.path:
                line += f" (value {short_json(issue.value, 80)})"
            if issue.hint:
                line += f" -- {issue.hint}"
            lines.append(line)
        raise FhirValidationError(
            f"Basic FHIR validation of '{template_name}' ({resource_type}) "
            f"failed with {len(issues)} error(s):\n" + "\n".join(lines),
            resource_type=resource_type,
            errors=errors,
            issues=issues,
            resource=payload,
            dropped_keys=dropped_keys,
            source=self.source,
        )
