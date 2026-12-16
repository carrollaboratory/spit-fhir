import json

import pytest
from rich.console import Console

from spit_fhir.exceptions import FhirValidationError
from spit_fhir.extract import process_rows
from spit_fhir.fhir_consumers import ValidateResourceBasic
from spit_fhir.issues import Issue
from spit_fhir.report import (
    FailureReporter,
    json_lines,
    render_failure,
    render_resource,
)

BAD_CONSENT = {
    "resourceType": "Consent",
    "id": "co-bad",
    "status": "active",
    "scope": {"text": "research"},
    "category": [{"text": "research"}],
    "provision": {
        "purpose": [
            {"code": "DUO:0000007"},
            {"coding": [{"code": "MONDO:0008608"}]},
        ]
    },
}
GOOD_CONSENT = {
    **BAD_CONSENT,
    "id": "co-good",
    "provision": {"purpose": [{"code": "DUO:0000042"}]},
}


def plain(renderable, width=100) -> str:
    console = Console(width=width, record=True, color_system=None, soft_wrap=True)
    console.print(renderable)
    return console.export_text()


@pytest.mark.parametrize(
    "value",
    [BAD_CONSENT, {"a": [], "b": {}, "c": [1, [2, {"d": None}]], "é": "ü"}, [], "x"],
)
def test_json_lines_matches_json_dumps(value):
    lines, _ = json_lines(value)
    assert "\n".join(lines) == json.dumps(value, indent=2, ensure_ascii=False)


def test_json_lines_spans():
    lines, spans = json_lines(BAD_CONSENT)
    first, last = spans[("provision", "purpose", 1, "coding")]
    assert lines[first].strip() == '"coding": ['
    assert lines[last].strip() == "]"
    assert spans[()] == (0, len(lines) - 1)


def test_report_marks_the_failing_lines():
    with pytest.raises(FhirValidationError) as info:
        ValidateResourceBasic()("Consent", "", BAD_CONSENT)
    text = plain(render_failure(info.value))

    assert "Consent co-bad · 1 issue" in text
    assert "Consent.provision.purpose[1].coding" in text
    marked = [line for line in text.splitlines() if line.startswith("▶")]
    assert len(marked) == 5  # the whole "coding": [ ... ] value
    assert marked[0].rstrip().endswith('"coding": [  ◀ 1')
    assert '"code": "MONDO:0008608"' in marked[2]


def test_missing_element_marks_its_parent():
    resource = {
        "resourceType": "Consent",
        "id": "co-x",
        "scope": {"text": "r"},
        "category": [{"text": "c"}],
    }
    issue = Issue(
        path=("status",), message="Required element `status` is missing", exact=False
    )
    marked = [
        line
        for line in plain(render_resource(resource, [issue])).splitlines()
        if line.startswith("▶")
    ]
    assert marked == ["▶  1 │ {  ◀ 1"]


def test_process_rows_reports_every_failure_and_keeps_going():
    seen = []

    def manifest(template_name, resource, payload):
        seen.append(payload["id"])

    console = Console(width=100, record=True, color_system=None)
    reporter = FailureReporter(console, full_reports=1)
    rows = [
        ("co-bad", "Consent", BAD_CONSENT),
        ("co-good", "Consent", json.dumps(GOOD_CONSENT)),  # text column
        ("co-bad2", "Consent", {**BAD_CONSENT, "id": "co-bad2"}),
    ]
    valid, invalid = process_rows(
        rows, [ValidateResourceBasic(), manifest], "t", reporter
    )

    assert (valid, invalid) == (1, 2)
    assert seen == ["co-good"]  # invalid resources never reach the manifest
    assert reporter.failures["Consent"] == 2
    out = console.export_text()
    assert out.count('"coding": [  ◀ 1') == 1  # only the first in full
    assert "✗ Consent co-bad2" in out  # the second compact


def test_process_rows_raises_without_a_reporter():
    with pytest.raises(FhirValidationError) as info:
        process_rows(
            [("row-7", "Consent", BAD_CONSENT)], [ValidateResourceBasic()], "t"
        )
    assert info.value.row_id == "row-7"
    assert info.value.resource_id == "co-bad"
