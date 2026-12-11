import pytest

from shared.filters import (
    MAX_FILTER_CONDITIONS, MAX_FILTER_DEPTH, MAX_FILTER_RULES, MAX_REGEX_LENGTH, validate_filter,
)


def _rule(match, action="accept", **extra):
    return {"id": "r", "order": 1, "match": match, "action": action, **extra}


def _filter(*rules):
    return {"name": "f", "rules": list(rules)}


def _nested(depth):
    match = {"always": True}
    for _ in range(depth - 1):
        match = {"not": match}
    return match


@pytest.mark.parametrize("filters", [
    None, {},
    _filter(_rule({"always": True})),
    _filter(
        _rule({"size": {"gt_bytes": 100}}, action="reject", reason="too big"),
        _rule({"all": [{"property": "model_run", "type": "string", "equals": "00"},
                       {"data_id": {"regex": r"^wis2/.*\.bufr$"}}]}, action="continue"),
        _rule({"bbox": {"north": 10, "south": 0, "east": 10, "west": 0}}),
    ),
    _filter(_rule(_nested(MAX_FILTER_DEPTH))),
])
def test_valid_filters(filters):
    assert validate_filter(filters) is None


@pytest.mark.parametrize("filters, message", [
    ([], None),  # empty list is falsy: treated as no filter
    ("x", "filter must be an object"),
    ({"rules": {}}, "'rules' must be a list"),
    (_filter("x"), "rule 0 must be an object"),
    (_filter({"order": 1, "match": {}, "action": "accept"}), "'id' is missing"),
    (_filter(_rule({}, action="drop")), "'action' must be one of"),
    (_filter({**_rule({}), "order": True}), "'order' is missing or has the wrong type"),
    (_filter(_rule({"all": {"always": True}})), "'all' must be a list"),
    (_filter(_rule({"any": ["x"]})), "conditions must be objects"),
    (_filter(_rule(_nested(MAX_FILTER_DEPTH + 1))), f"nested more than {MAX_FILTER_DEPTH} deep"),
    (_filter(*[_rule({"always": True})] * (MAX_FILTER_RULES + 1)), f"more than {MAX_FILTER_RULES} rules"),
    (_filter(_rule({"any": [{"always": True}] * MAX_FILTER_CONDITIONS})),
     f"more than {MAX_FILTER_CONDITIONS} conditions"),
    (_filter(_rule({"property": "p", "regex": "("})), "invalid 'regex'"),
    (_filter(_rule({"href": {"regex": "a" * (MAX_REGEX_LENGTH + 1)}})), f"longer than {MAX_REGEX_LENGTH}"),
    (_filter(_rule({"topic": {"regex": 5}})), "'regex' must be a string"),
])
def test_invalid_filters(filters, message):
    error = validate_filter(filters)
    if message is None:
        assert error is None
    else:
        assert message in error
