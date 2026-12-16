import pytest

from spit_fhir.exceptions import FhirValidationError
from spit_fhir.fhir_consumers import ValidateResourceBasic
from spit_fhir.fhir_consumers.utils import scrub_empty
from spit_fhir.issues import (
    fhirpath,
    issues_from_operation_outcome,
    parse_fhirpath,
    scrub_map,
)


def validate(resource: dict) -> FhirValidationError:
    with pytest.raises(FhirValidationError) as info:
        ValidateResourceBasic()(resource["resourceType"], "", resource)
    return info.value


def by_path(err: FhirValidationError) -> dict:
    return {fhirpath(err.resource_type, i.path): i for i in err.issues}


CONSENT = {
    "resourceType": "Consent",
    "id": "co-1",
    "status": "active",
    "scope": {"text": "research"},
    "category": [{"text": "research"}],
}


def test_codeable_concept_in_a_coding_list_gets_a_hint():
    err = validate(
        {
            **CONSENT,
            "provision": {
                "purpose": [
                    {"code": "DUO:0000007"},
                    {"coding": [{"code": "MONDO:0008608"}]},
                ]
            },
        }
    )
    issue = by_path(err)["Consent.provision.purpose[1].coding"]
    assert issue.message == "`coding` is not an element of Coding"
    assert "list of Codings" in issue.hint
    assert err.resource_id == "co-1"


def test_coding_fields_on_a_codeable_concept_get_a_hint():
    err = validate({**CONSENT, "scope": {"code": "research"}})
    issue = by_path(err)["Consent.scope.code"]
    assert "wraps its Codings" in issue.hint


def test_choice_type_typo_lists_the_alternatives():
    err = validate(
        {
            "resourceType": "Observation",
            "status": "final",
            "code": {"text": "x"},
            "valueFoo": 1,
        }
    )
    issue = by_path(err)["Observation.valueFoo"]
    assert issue.hint.startswith("`value[x]` takes one of:")
    assert "valueQuantity" in issue.hint


def test_misspelt_element_suggests_the_right_one():
    err = validate({**CONSENT, "policyRule": {"codding": [{"code": "x"}]}})
    assert by_path(err)["Consent.policyRule.codding"].hint == "Did you mean `coding`?"


def test_missing_required_element_points_at_its_parent():
    err = validate(
        {
            "resourceType": "Observation",
            "status": "final",
            "code": {"text": "x"},
            "component": [{"valueString": "a"}],
        }
    )
    issue = by_path(err)["Observation.component[0].code"]
    assert issue.message == "Required element `code` is missing"
    assert issue.expected == "CodeableConcept[1..1]"
    assert not issue.exact


def test_bad_primitive_explains_the_format():
    err = validate({**CONSENT, "dateTime": "2020-02-30T10:00"})
    issue = by_path(err)["Consent.dateTime"]
    assert issue.message.startswith("Not a valid FHIR dateTime")
    assert "YYYY-MM-DD" in issue.hint


def test_object_where_a_list_belongs():
    err = validate({"resourceType": "Patient", "name": {"family": "x"}})
    issue = by_path(err)["Patient.name"]
    assert issue.message == "`name` must be a list (HumanName[0..*]), got an object"


def test_list_where_an_object_belongs():
    err = validate({**CONSENT, "provision": [{"type": "permit"}]})
    issue = by_path(err)["Consent.provision"]
    assert "must be a ConsentProvision object, got a list" in issue.message
    assert "single ConsentProvision" in issue.hint


def test_string_where_a_codeable_concept_belongs():
    err = validate({"resourceType": "Patient", "maritalStatus": "S"})
    issue = by_path(err)["Patient.maritalStatus"]
    assert "must be a CodeableConcept object, got a string" in issue.message


def test_alias_keys_come_back_as_json_names():
    # `class` is class_fhir in python; the issue must name the JSON key
    err = validate({"resourceType": "Encounter", "status": "planned", "class": "AMB"})
    assert "Encounter.class" in by_path(err)


def test_unknown_resource_type():
    err = validate({"resourceType": "Patientt"})
    assert "not an R4B resource type" in str(err)


@pytest.mark.parametrize(
    "expression, path, complete",
    [
        (
            "Consent.provision.purpose[2].coding",
            ("provision", "purpose", 2, "coding"),
            True,
        ),
        (
            "Patient.extension[0].value.ofType(Coding)",
            ("extension", 0, "valueCoding"),
            True,
        ),
        ("Patient.extension('http://a.b/c.d').value", ("extension",), False),
        ("Bundle.entry[1].resource.where(id='x')", ("entry", 1, "resource"), False),
        ("Patient", (), True),
    ],
)
def test_parse_fhirpath(expression, path, complete):
    assert parse_fhirpath(expression, expression.split(".")[0].split("(")[0]) == (
        path,
        complete,
    )


def test_operation_outcome_issues():
    outcome = {
        "resourceType": "OperationOutcome",
        "issue": [
            {
                "severity": "error",
                "code": "structure",
                "diagnostics": "Unrecognized property 'coding'",
                "expression": ["Consent.provision.purpose[2]"],
            },
            {
                "severity": "warning",
                "code": "code-invalid",
                "details": {"text": "Code not in value set"},
                "location": ["Consent.category[0].coding[0]"],
            },
            {"severity": "error", "diagnostics": "Profile not found"},
        ],
    }
    issues = issues_from_operation_outcome(outcome, "Consent")
    assert [i.path for i in issues] == [
        ("provision", "purpose", 2),
        ("category", 0, "coding", 0),
        (),
    ]
    assert issues[1].severity == "warning"
    assert issues[1].message == "Code not in value set"
    assert issues[2].message == "Profile not found"


SCRUB_CASES = [
    {"a": "", "b": "keep"},
    {"a": {"b": ""}},
    {"a": [1, 2, ""]},
    {"a": ["", ""]},
    {"a": [None, {"b": None}, {"c": [None]}, 0, False, "x"], "d": None},
    {"resourceType": "Patient", "id": "abc", "active": True},
]


@pytest.mark.parametrize("payload", SCRUB_CASES)
def test_scrub_map_matches_scrub_empty(payload):
    assert scrub_map(payload)[0] == scrub_empty(payload)


def test_issue_paths_point_at_the_stored_resource():
    # the "" and null items are dropped before validation, so the bad item
    # is purpose[0] in the validated copy but purpose[2] as stored
    resource = {
        **CONSENT,
        "provision": {"purpose": ["", {"coding": [None]}, {"coding": [{"code": "x"}]}]},
    }
    err = validate(resource)
    paths = sorted(fhirpath("Consent", i.path) for i in err.issues)
    assert paths == [
        "Consent.provision.purpose[1].coding[0]",  # the null
        "Consent.provision.purpose[2].coding",  # CodeableConcept in Coding[]
    ]
    assert err.resource is resource
    assert err.dropped_keys == ["provision.purpose[]"]


def test_nulls_are_errors_even_when_the_rest_is_valid():
    err = validate({**CONSENT, "provision": {"purpose": [{"code": "x"}, None]}})
    (issue,) = err.issues
    assert fhirpath("Consent", issue.path) == "Consent.provision.purpose[1]"
    assert issue.message == "null is not allowed in FHIR JSON"
    assert "inside arrays" in issue.hint


def test_valid_resource_passes():
    ValidateResourceBasic()(
        "Consent", "", {**CONSENT, "provision": {"purpose": [{"code": "x"}]}}
    )
