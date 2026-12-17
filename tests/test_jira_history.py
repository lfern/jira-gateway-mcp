import importlib

import pytest
import responses
from responses import matchers

from gateway.jira_client import (
    HISTORY_MAX_CHANGES,
    HISTORY_MAX_VALUE_LEN,
    JiraClient,
    JiraError,
    validate_history_fields,
)
from tests.conftest import make_config

BASE = "https://api.atlassian.com/ex/jira/cloud-id/rest/api/3"
CHANGELOG = f"{BASE}/issue/PROJ-7/changelog"


def _add_issue(key="PROJ-7", project="PROJ"):
    responses.add(responses.GET, f"{BASE}/issue/{key}", json={"key": key, "fields": {"project": {"key": project}}})


def _history(hid, items, name="Ana", created="2026-12-01T10:00:00.000+0100"):
    return {
        "id": str(hid),
        "author": {"displayName": name} if name else None,
        "created": created,
        "items": items,
    }


def _status(frm, to):
    return {"field": "status", "fieldId": "status", "fromString": frm, "toString": to}


def _add_page(start, values, total, is_last):
    responses.add(
        responses.GET,
        CHANGELOG,
        json={"startAt": start, "maxResults": 100, "total": total, "isLast": is_last, "values": values},
        match=[matchers.query_param_matcher({"startAt": str(start), "maxResults": "100"})],
    )


@pytest.fixture
def client(cfg):
    return JiraClient(cfg)


def test_validate_history_fields():
    assert validate_history_fields(None) is None
    assert validate_history_fields(["Status", " Story Points "]) == {"status", "story points"}
    assert validate_history_fields(["customfield_10016"]) == {"customfield_10016"}
    for bad in ([], "status", ["a" * 61], ['sta"tus'], [1], ["x"] * 21):
        with pytest.raises(JiraError, match="fields inválido"):
            validate_history_fields(bad)


@responses.activate
def test_history_flattens_items_in_order(client):
    _add_issue()
    _add_page(
        0,
        [
            _history(1, [_status("To Do", "In Progress"), {"field": "assignee", "fieldId": "assignee", "fromString": None, "toString": "Ana"}]),
            _history(2, [_status("In Progress", "Done")], name="Luis", created="2026-12-02T10:00:00.000+0100"),
        ],
        total=2,
        is_last=True,
    )

    result = client.get_history("PROJ-7")

    assert result["truncated"] is False
    assert result["total_changes"] == 2
    assert result["entries"] == [
        {"change_id": "1", "author": "Ana", "created": "2026-12-01T10:00:00.000+0100",
         "field": "status", "field_id": "status", "from": "To Do", "to": "In Progress"},
        {"change_id": "1", "author": "Ana", "created": "2026-12-01T10:00:00.000+0100",
         "field": "assignee", "field_id": "assignee", "from": None, "to": "Ana"},
        {"change_id": "2", "author": "Luis", "created": "2026-12-02T10:00:00.000+0100",
         "field": "status", "field_id": "status", "from": "In Progress", "to": "Done"},
    ]


@responses.activate
def test_history_filters_by_field_id_or_name(client):
    _add_issue()
    _add_page(
        0,
        [
            _history(1, [_status("To Do", "In Progress")]),
            _history(2, [{"field": "Story Points", "fieldId": "customfield_10016", "fromString": "3", "toString": "5"}]),
            _history(3, [{"field": "labels", "fieldId": "labels", "fromString": "", "toString": "x"}]),
        ],
        total=3,
        is_last=True,
    )

    result = client.get_history("PROJ-7", ["STATUS", "story points"])

    assert [e["change_id"] for e in result["entries"]] == ["1", "2"]


@responses.activate
def test_history_follows_pages(client):
    _add_issue()
    _add_page(0, [_history(i, [_status("A", "B")]) for i in range(100)], total=150, is_last=False)
    _add_page(100, [_history(i, [_status("B", "C")]) for i in range(100, 150)], total=150, is_last=True)

    result = client.get_history("PROJ-7")

    assert len(result["entries"]) == 150
    assert result["entries"][-1]["change_id"] == "149"
    assert result["truncated"] is False


@responses.activate
def test_history_over_cap_keeps_newest_and_marks_truncated(client):
    total = HISTORY_MAX_CHANGES + 120
    start = total - HISTORY_MAX_CHANGES
    _add_issue()
    _add_page(0, [_history(i, [_status("A", "B")]) for i in range(100)], total=total, is_last=False)
    for page_start in range(start, total, 100):
        end = min(page_start + 100, total)
        _add_page(page_start, [_history(i, [_status("A", "B")]) for i in range(page_start, end)],
                  total=total, is_last=end == total)

    result = client.get_history("PROJ-7")

    ids = [e["change_id"] for e in result["entries"]]
    assert len(ids) == HISTORY_MAX_CHANGES
    assert ids[0] == str(start)
    assert ids[-1] == str(total - 1)
    assert result["truncated"] is True
    assert result["total_changes"] == total


@responses.activate
def test_history_missing_author_and_long_values(client):
    _add_issue()
    long_text = "x" * (HISTORY_MAX_VALUE_LEN + 50)
    _add_page(
        0,
        [_history(1, [{"field": "description", "fieldId": "description", "fromString": long_text, "toString": "corta"}], name=None)],
        total=1,
        is_last=True,
    )

    entry = client.get_history("PROJ-7")["entries"][0]

    assert entry["author"] is None
    assert entry["from"] == "x" * HISTORY_MAX_VALUE_LEN + "…"
    assert entry["to"] == "corta"


@responses.activate
def test_history_rejects_issue_moved_to_other_project(client):
    _add_issue(project="OTRO")

    with pytest.raises(JiraError, match="se ha movido"):
        client.get_history("PROJ-7")

    assert len(responses.calls) == 1


@responses.activate
def test_history_bad_fields_fails_without_calling_jira(client):
    with pytest.raises(JiraError):
        client.get_history("PROJ-7", ['x"'])

    assert len(responses.calls) == 0


@responses.activate
def test_history_jira_error(client):
    _add_issue()
    responses.add(responses.GET, CHANGELOG, status=500)

    with pytest.raises(JiraError, match="historial"):
        client.get_history("PROJ-7")


@pytest.fixture
def server(monkeypatch):
    for name, value in {
        "JIRA_EMAIL": "jira@example.com",
        "JIRA_API_TOKEN": "t",
        "JIRA_CLOUD_ID": "cloud-id",
        "JIRA_SITE_URL": "https://example.atlassian.net",
        "JIRA_PROJECT_KEY": "PROJ",
    }.items():
        monkeypatch.setenv(name, value)
    import gateway.server

    module = importlib.reload(gateway.server)
    monkeypatch.setattr(module, "_jira", JiraClient(make_config()))
    return module


@responses.activate
def test_tool_returns_status_changes(server):
    _add_issue()
    _add_page(0, [_history(1, [_status("To Do", "In Progress")])], total=1, is_last=True)

    result = server.list_task_history("PROJ-7", ["status"])

    assert result["entries"][0]["to"] == "In Progress"


def test_tool_returns_error_dict(server):
    assert "error" in server.list_task_history("OTRO-1")
