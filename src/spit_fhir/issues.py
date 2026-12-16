"""
Validation issues in a shape the error report can use.

Both validators produce `Issue`s: `ValidateResourceBasic` from pydantic's
errors (fhir.resources) and `ValidateAgainstIG` from the FHIR server's
OperationOutcome. Each issue knows where it is in the resource (`path`, the
JSON keys and list indices leading to it), so the report can point at the
exact lines of the resource, and says what went wrong in FHIR terms rather
than pydantic's.
"""

from __future__ import annotations

import difflib
import json
import re
import types
import typing
from dataclasses import dataclass, field
from typing import Any

Path = tuple[str | int, ...]

_MISSING = object()


@dataclass
class ElementInfo:
    """What fhir.resources knows about one element of a resource."""

    key: str  # the JSON property name, e.g. "class" or "_status"
    type_name: str  # FHIR type: "Coding", "dateTime", "ConsentProvision"
    is_list: bool
    required: bool
    enum_values: list[str] = field(default_factory=list)
    model: Any = None  # fhir.resources model class, for complex types

    @property
    def cardinality(self) -> str:
        return f"{1 if self.required else 0}..{'*' if self.is_list else 1}"

    @property
    def label(self) -> str:
        """e.g. Coding[0..*]"""
        return f"{self.type_name}[{self.cardinality}]"


@dataclass
class Issue:
    """One problem with a resource."""

    path: Path  # location in the resource; () is the resource itself
    message: str
    severity: str = "error"  # error | warning | information (OperationOutcome terms)
    hint: str | None = None
    expected: str | None = None  # expected FHIR type, e.g. "Coding[0..*]"
    value: Any = _MISSING  # the offending value, if there is one
    code: str | None = None  # pydantic error type or OperationOutcome code
    source: str = "fhir.resources"
    exact: bool = True  # False: the element isn't in the resource (e.g. missing)

    @property
    def has_value(self) -> bool:
        return self.value is not _MISSING


def fhirpath(resource_type: str, path: Path) -> str:
    """("provision", "purpose", 2) -> Consent.provision.purpose[2]"""
    out = resource_type or "Resource"
    for seg in path:
        out += f"[{seg}]" if isinstance(seg, int) else f".{seg}"
    return out


def short_json(value: Any, limit: int = 120) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------
# What fhir.resources knows about a model's elements
# --------------------------------------------------------------------------


def _unwrap(annotation) -> tuple[Any, bool]:
    """Optional[List[X]] -> (X, True); Optional[X] -> (X, False)."""
    is_list = False
    while True:
        origin = typing.get_origin(annotation)
        if origin is typing.Union or origin is types.UnionType:
            args = [a for a in typing.get_args(annotation) if a is not type(None)]
            annotation = args[0]
        elif origin is list:
            is_list = True
            annotation = typing.get_args(annotation)[0]
        else:
            return annotation, is_list


def _type_of(annotation) -> tuple[str, Any]:
    """(FHIR type name, model class or None) for an unwrapped annotation."""
    if hasattr(annotation, "get_model_klass"):
        model = annotation.get_model_klass()
        return model.__name__, model
    if typing.get_origin(annotation) is typing.Annotated:
        # primitives: Annotated[str, Code()], Annotated[datetime, DateTime()]
        meta = typing.get_args(annotation)[1:]
        if meta:
            name = type(meta[0]).__name__
            return name[:1].lower() + name[1:], None
    return getattr(annotation, "__name__", str(annotation)), None


_ELEMENTS: dict[Any, dict[str, ElementInfo]] = {}


def elements(model) -> dict[str, ElementInfo]:
    """JSON property name -> ElementInfo, for a fhir.resources model class."""
    cached = _ELEMENTS.get(model)
    if cached is not None:
        return cached
    out: dict[str, ElementInfo] = {}
    for name, info in model.model_fields.items():
        if name == "fhir_comments":
            continue
        key = info.alias or name
        extra = (
            info.json_schema_extra if isinstance(info.json_schema_extra, dict) else {}
        )
        inner, is_list = _unwrap(info.annotation)
        type_name, sub_model = _type_of(inner)
        out[key] = ElementInfo(
            key=key,
            type_name=type_name,
            is_list=is_list,
            required=bool(extra.get("element_required")) or info.is_required(),
            enum_values=list(extra.get("enum_values") or []),
            model=sub_model,
        )
    _ELEMENTS[model] = out
    return out


def _element_names(model) -> list[str]:
    return [k for k in elements(model) if not k.startswith("_")]


def _lookup(model, seg: str) -> ElementInfo | None:
    """Find an element by JSON key or by python field name (class_fhir)."""
    if model is None:
        return None
    found = elements(model).get(seg)
    if found is not None:
        return found
    info = model.model_fields.get(seg)
    if info is not None:
        return elements(model).get(info.alias or seg)
    return None


@dataclass
class _Walk:
    path: Path  # JSON keys / indices
    parent_model: Any  # model holding the last element
    info: ElementInfo | None  # the last element, if known
    parent_info: ElementInfo | None  # the element holding it, if known


def _walk(root_model, loc: tuple) -> _Walk:
    """Follow a pydantic loc through the model, translating names to JSON keys."""
    model = root_model
    path: list = []
    info: ElementInfo | None = None
    parent_info: ElementInfo | None = None
    parent_model = root_model
    for seg in loc:
        if isinstance(seg, int):
            path.append(seg)
            continue
        parent_model, parent_info = model, info
        info = _lookup(model, seg)
        path.append(info.key if info else seg)
        model = info.model if info else None
    return _Walk(tuple(path), parent_model, info, parent_info)


# --------------------------------------------------------------------------
# pydantic errors -> Issues
# --------------------------------------------------------------------------

_CODING_KEYS = {"system", "version", "code", "display", "userSelected"}

# What a valid value of each FHIR primitive looks like (for hints)
PRIMITIVE_FORMATS = {
    "date": "YYYY, YYYY-MM or YYYY-MM-DD",
    "dateTime": "YYYY, YYYY-MM, YYYY-MM-DD or YYYY-MM-DDThh:mm:ss+zz:zz (time needs a zone)",
    "instant": "YYYY-MM-DDThh:mm:ss.sss+zz:zz (full date, time and zone)",
    "time": "hh:mm:ss",
    "uri": "a URI with no whitespace",
    "url": "an absolute URL",
    "canonical": "a canonical URL, optionally |version",
    "id": "1-64 characters of A-Z a-z 0-9 - .",
    "code": "a non-empty token without leading/trailing whitespace",
    "oid": "urn:oid: followed by a dotted number",
    "uuid": "urn:uuid: followed by a UUID",
    "positiveInt": "an integer > 0",
    "unsignedInt": "an integer >= 0",
    "integer": "a 32-bit integer",
    "decimal": "a JSON number",
    "boolean": "true or false (JSON booleans, not strings)",
}

_CHOICE_RE = re.compile(r"from this list \[(?P<fields>[^\]]*)\], but got (?P<got>\w+)")


def _json_kind(value) -> str:
    if isinstance(value, dict):
        return "an object"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    return "null" if value is None else type(value).__name__


def _choice_alternatives(model, key: str) -> list[str]:
    """For "valueFoo": every value[x] form the model allows."""
    m = re.match(r"[a-z]+", key)
    if not m or model is None:
        return []
    prefix = m.group(0)
    return [
        k
        for k in _element_names(model)
        if k.startswith(prefix) and k[len(prefix) : len(prefix) + 1].isupper()
    ]


def _extra_hint(walk: _Walk, key: str, value) -> str | None:
    parent_type = walk.parent_model.__name__ if walk.parent_model else None
    holder = walk.parent_info
    if parent_type == "Coding" and key == "coding":
        where = f"`{holder.key}`" if holder else "This element"
        return (
            f"{where} is a list of Codings ({holder.label if holder else 'Coding'}), "
            "not CodeableConcepts: put the {system, code, display} objects in it "
            'directly, without the {"coding": [...]} wrapper.'
        )
    if parent_type == "CodeableConcept" and key in _CODING_KEYS:
        return (
            "A CodeableConcept wraps its Codings: "
            '{"coding": [{"system": ..., "code": ..., "display": ...}], "text": ...}.'
        )
    if walk.parent_model is None:
        return None
    alternatives = _choice_alternatives(walk.parent_model, key)
    if len(alternatives) > 1:
        prefix = re.match(r"[a-z]+", key).group(0)  # type: ignore[union-attr]
        return f"`{prefix}[x]` takes one of: " + ", ".join(alternatives)
    names = _element_names(walk.parent_model)
    close = difflib.get_close_matches(key, names, n=3, cutoff=0.6)
    if close:
        return "Did you mean " + " or ".join(f"`{c}`" for c in close) + "?"
    if len(names) <= 20:
        return f"{parent_type} has: " + ", ".join(names)
    return None


def issue_from_pydantic(error: dict, root_model) -> Issue:
    """Translate one pydantic error (from ValidationError.errors()) into an Issue."""
    etype = error.get("type", "")
    loc = tuple(error.get("loc", ()))
    if etype == "model_validation_format" and loc and loc[-1] == "root":
        loc = loc[:-1]  # fhir_core reports a wrong-kind value at <element>.root
    msg = error.get("msg", "")
    value = error.get("input", _MISSING)
    walk = _walk(root_model, loc)
    info = walk.info
    key = walk.path[-1] if walk.path else None
    expected = info.label if info else None

    issue = Issue(
        path=walk.path, message=msg, code=etype, expected=expected, value=value
    )

    if etype == "extra_forbidden":
        where = walk.parent_model.__name__ if walk.parent_model else "this element"
        issue.message = f"`{key}` is not an element of {where}"
        issue.hint = _extra_hint(walk, str(key), value)
        issue.expected = None
    elif etype in ("missing", "model_field_validation.missing"):
        issue.message = f"Required element `{key}` is missing"
        issue.exact = False
        issue.value = _MISSING
        if info and info.enum_values:
            issue.hint = "One of: " + ", ".join(info.enum_values)
    elif etype == "value_error" and not loc:
        issue.value = _MISSING  # the whole resource
        m = _CHOICE_RE.search(msg)
        if m:
            fields = [f.strip().strip("'\"") for f in m.group("fields").split(",")]
            stem = re.match(r"[a-z]+", fields[0])
            choice = f"`{stem.group(0)}[x]`" if stem else "this choice element"
            if m.group("got") == "multiple":
                present = [
                    f
                    for f in fields
                    if isinstance(error.get("input"), dict) and f in error["input"]
                ]
                issue.message = (
                    f"Only one of {', '.join(present or fields)} may be present: "
                    f"they are alternatives of {choice}"
                )
            else:
                issue.message = f"{choice} is required: give one of {', '.join(fields)}"
        else:
            issue.message = msg.removeprefix("Value error, ")
    elif etype == "value_error":
        issue.message = msg.removeprefix("Value error, ")
        if info and info.type_name in PRIMITIVE_FORMATS:
            issue.message = f"Not a valid FHIR {info.type_name}: {short_json(value)}"
            issue.hint = f"Expected {PRIMITIVE_FORMATS[info.type_name]}."
    elif etype == "list_type":
        issue.message = f"`{key}` must be a list ({expected}), got {_json_kind(value)}"
        if not isinstance(value, list):
            issue.hint = "Wrap the value in [ ]."
    elif etype in (
        "model_type",
        "dict_type",
        "model_attributes_type",
        "model_validation_format",
        "json_invalid",
    ) and not isinstance(value, dict):
        # a complex element given a list, string, number...
        type_name = info.type_name if info else "object"
        issue.message = f"`{key}` must be a {type_name} object, got {_json_kind(value)}"
        if isinstance(value, list) and info and not info.is_list:
            issue.hint = f"`{key}` holds a single {type_name} ({expected}), not a list."
        elif isinstance(value, str) and type_name in ("CodeableConcept", "Coding"):
            issue.hint = f"Coded values need a {type_name}, not a bare string or CURIE."
    elif key is not None and info is not None:
        issue.message = f"`{key}` ({info.type_name}): {msg}"
        if info.type_name in PRIMITIVE_FORMATS:
            issue.hint = (
                f"A FHIR {info.type_name} is {PRIMITIVE_FORMATS[info.type_name]}."
            )
    return issue


def issues_from_pydantic(errors: list[dict], root_model) -> list[Issue]:
    return [issue_from_pydantic(e, root_model) for e in errors]


# --------------------------------------------------------------------------
# OperationOutcome (IG validation) -> Issues
# --------------------------------------------------------------------------

# One FHIRPath step: name, optional (args) -- args may hold quoted strings with
# dots or parens, e.g. extension('http://...') -- and an optional [index].
_STEP = re.compile(
    r"\.?(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\((?P<args>(?:[^()']|'[^']*')*)\))?"
    r"(?:\[(?P<index>\d+)\])?"
)


def parse_fhirpath(
    expression: str, resource_type: str | None = None
) -> tuple[Path, bool]:
    """Turn a simple FHIRPath into JSON path segments.

    Returns (path, complete): complete is False when the expression uses
    something we can't follow (where(), resolve(), ...), in which case path
    covers the part before it.

    >>> parse_fhirpath("Consent.provision.purpose[2].coding", "Consent")
    (('provision', 'purpose', 2, 'coding'), True)
    >>> parse_fhirpath("Patient.extension[0].value.ofType(Coding)", "Patient")
    (('extension', 0, 'valueCoding'), True)
    """
    path: list = []
    pos = 0
    first = True
    while pos < len(expression):
        m = _STEP.match(expression, pos)
        if not m or m.end() == pos:
            return tuple(path), False
        pos = m.end()
        name, args, index = m.group("name"), m.group("args"), m.group("index")
        if first:
            first = False
            if name[:1].isupper() and (resource_type is None or name == resource_type):
                continue  # the resource type itself
        if args is not None:
            if name == "ofType" and path and isinstance(path[-1], str):
                t = args.strip().strip("'")
                t = t.split(".")[-1]  # FHIR.string
                path[-1] = path[-1] + t[:1].upper() + t[1:]
            elif name == "extension":
                # extension('url'): some entry of extension; point at the list
                path.append(name)
                return tuple(path), False
            else:
                return tuple(path), False
        else:
            path.append(name)
        if index is not None:
            path.append(int(index))
    return tuple(path), True


def issues_from_operation_outcome(outcome: dict, resource_type: str) -> list[Issue]:
    issues = []
    for raw in outcome.get("issue", []) if isinstance(outcome, dict) else []:
        expressions = raw.get("expression") or raw.get("location") or []
        path: Path = ()
        exact = False
        where = expressions[0] if expressions else None
        if where:
            path, exact = parse_fhirpath(where, resource_type)
        message = (
            (raw.get("details") or {}).get("text")
            or raw.get("diagnostics")
            or "Unknown problem"
        )
        issue = Issue(
            path=path,
            message=message,
            severity=raw.get("severity", "error"),
            code=raw.get("code"),
            source="IG validation",
            exact=exact,
        )
        if where and not exact:
            issue.hint = f"Reported at {where}"
        issues.append(issue)
    return issues


# --------------------------------------------------------------------------
# The resource as stored vs. as validated
# --------------------------------------------------------------------------


def null_issues(payload: Any, path: Path = ()) -> list[Issue]:
    """FHIR JSON never allows null. jsonb_strip_nulls drops null object
    members but not nulls inside arrays, e.g. jsonb_build_array(NULL)."""
    found: list[Issue] = []
    if payload is None:
        in_list = bool(path) and isinstance(path[-1], int)
        found.append(
            Issue(
                path=path,
                message="null is not allowed in FHIR JSON",
                hint=(
                    "Leave the item out of the array instead. In SQL, "
                    "jsonb_strip_nulls doesn't remove nulls inside arrays: filter "
                    "them before aggregating (jsonb_agg(x) filter (where x is not "
                    "null)) or build the array only when the value is present."
                    if in_list
                    else "Leave the element out instead (jsonb_strip_nulls does this)."
                ),
                code="null",
                source="spit-fhir",
            )
        )
    elif isinstance(payload, dict):
        for k, v in payload.items():
            found.extend(null_issues(v, path + (k,)))
    elif isinstance(payload, list):
        for i, v in enumerate(payload):
            found.extend(null_issues(v, path + (i,)))
    return found


def scrub_map(
    obj: Any, path: Path = (), new_path: Path = ()
) -> tuple[Any, dict[Path, Path]]:
    """Same result as utils.scrub_empty, plus a map from each path in the
    cleaned copy to the path of the same value in `obj`. Dropping items
    from a list shifts the indices after them; this undoes that, so issues
    found in the cleaned copy can point at the resource as stored."""
    mapping: dict[Path, Path] = {}
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            if v == "" and isinstance(v, str):
                continue
            res, sub = scrub_map(v, path + (k,), new_path + (k,))
            if res is not None:
                cleaned[k] = res
                mapping.update(sub)
        if not cleaned:
            return None, {}
        mapping[new_path] = path
        return cleaned, mapping
    if isinstance(obj, list):
        items = []
        for i, item in enumerate(obj):
            if item == "" and isinstance(item, str):
                continue
            res, sub = scrub_map(item, path + (i,), new_path + (len(items),))
            if res is not None:
                items.append(res)
                mapping.update(sub)
        if not items:
            return None, {}
        mapping[new_path] = path
        return items, mapping
    if obj is None:
        return None, {}
    return obj, {new_path: path}


def to_original(path: Path, mapping: dict[Path, Path]) -> Path:
    """Translate a path in the cleaned copy back to the stored resource."""
    for n in range(len(path), -1, -1):
        prefix = tuple(path[:n])
        if prefix in mapping:
            return mapping[prefix] + tuple(path[n:])
    return path
