import importlib
from urllib.parse import parse_qs, urlparse

import pytest
import responses

from gateway.bitbucket_client import BitbucketClient, BitbucketError
from tests.conftest import make_config

PRS_URL = "https://api.bitbucket.org/2.0/repositories/dividend-refund/refunder-react/pullrequests"


def _pr(pr_id, state="MERGED", updated_on="2026-12-04T08:11:27.123456+00:00", closed_by="Luis", **extra):
    body = {
        "id": pr_id,
        "title": f"fix: PR {pr_id}",
        "state": state,
        "created_on": "2026-12-04T07:38:34.000000+00:00",
        "updated_on": updated_on,
        "source": {"branch": {"name": f"bugfix/REF-{pr_id}"}},
        "destination": {"branch": {"name": "pre"}},
        "author": {"display_name": "Luis"},
        "closed_by": {"display_name": closed_by} if closed_by else None,
        "links": {"html": {"href": f"https://bitbucket.org/dividend-refund/refunder-react/pull-requests/{pr_id}"}},
    }
    body.update(extra)
    return body


def _query(call):
    return parse_qs(urlparse(call.request.url).query)


# --- Llamada a Bitbucket -----------------------------------------------------


@responses.activate
def test_list_pull_requests_builds_query_and_output(cfg):
    responses.add(
        responses.GET,
        PRS_URL,
        json={"values": [_pr(1435, description="## Qué hace"), _pr(1434, state="OPEN", closed_by=None)]},
    )

    out = BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03")

    q = _query(responses.calls[0])
    assert q["state"] == ["OPEN", "MERGED", "DECLINED", "SUPERSEDED"]
    assert q["q"] == [
        '(state = "OPEN" OR state = "MERGED" OR state = "DECLINED" OR state = "SUPERSEDED") '
        "AND updated_on >= 2026-12-03T00:00:00+00:00"
    ]
    assert q["sort"] == ["-updated_on"]
    assert q["pagelen"] == ["50"]
    assert out["repo_slug"] == "refunder-react"
    assert out["updated_since"] == "2026-12-03T00:00:00+00:00"
    assert out["truncated"] is False
    first, second = out["result"]
    assert first == {
        "id": 1435,
        "title": "fix: PR 1435",
        "source": "bugfix/REF-1435",
        "destination": "pre",
        "author": "Luis",
        "state": "MERGED",
        "created_on": "2026-12-04T07:38:34.000000+00:00",
        "updated_on": "2026-12-04T08:11:27.123456+00:00",
        "closed_by": "Luis",
        "description": "## Qué hace",
        "url": "https://bitbucket.org/dividend-refund/refunder-react/pull-requests/1435",
    }
    # Sin descripción en el listado → null, sin llamada extra por PR.
    assert second["description"] is None
    assert second["closed_by"] is None
    assert len(responses.calls) == 1


@responses.activate
def test_list_pull_requests_converts_offset_to_utc(cfg):
    responses.add(responses.GET, PRS_URL, json={"values": []})

    out = BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03T00:00:00+01:00")

    assert out["updated_since"] == "2026-12-02T23:00:00+00:00"
    assert "updated_on >= 2026-12-02T23:00:00+00:00" in _query(responses.calls[0])["q"][0]


# --- Filtros ---------------------------------------------------------------


@responses.activate
def test_list_pull_requests_drops_prs_older_than_updated_since(cfg):
    responses.add(
        responses.GET,
        PRS_URL,
        json={"values": [_pr(2), _pr(1, updated_on="2026-12-02T23:59:59+00:00")]},
    )

    out = BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03")

    assert [p["id"] for p in out["result"]] == [2]


@responses.activate
def test_list_pull_requests_only_requested_states(cfg):
    responses.add(
        responses.GET,
        PRS_URL,
        json={"values": [_pr(3, state="MERGED"), _pr(2, state="OPEN"), _pr(1, state="DECLINED")]},
    )

    out = BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03", states=["merged"])

    assert [p["id"] for p in out["result"]] == [3]
    q = _query(responses.calls[0])
    assert q["state"] == ["MERGED"]
    assert q["q"][0].startswith('(state = "MERGED") AND ')


# --- Paginación --------------------------------------------------------------


@responses.activate
def test_list_pull_requests_joins_pages(cfg):
    responses.add(responses.GET, PRS_URL, json={"values": [_pr(4), _pr(3)], "next": f"{PRS_URL}?page=2"})
    responses.add(responses.GET, PRS_URL, json={"values": [_pr(2), _pr(1)]})

    out = BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03")

    assert [p["id"] for p in out["result"]] == [4, 3, 2, 1]
    assert out["truncated"] is False
    assert len(responses.calls) == 2
    assert responses.calls[1].request.url == f"{PRS_URL}?page=2"


@responses.activate
def test_list_pull_requests_truncates_at_limit(cfg):
    responses.add(responses.GET, PRS_URL, json={"values": [_pr(4), _pr(3)], "next": f"{PRS_URL}?page=2"})
    responses.add(responses.GET, PRS_URL, json={"values": [_pr(2), _pr(1)]})

    out = BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03", limit=3)

    assert [p["id"] for p in out["result"]] == [4, 3, 2]
    assert out["truncated"] is True


@responses.activate
def test_list_pull_requests_not_truncated_when_exactly_limit(cfg):
    responses.add(responses.GET, PRS_URL, json={"values": [_pr(2), _pr(1)]})

    out = BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03", limit=2)

    assert out["truncated"] is False


# --- Errores sin llamar a Bitbucket -------------------------------------------


@responses.activate
def test_list_pull_requests_rejects_repo_not_allowed(cfg):
    client = BitbucketClient(cfg)
    with pytest.raises(BitbucketError, match="repo no permitido"):
        client.list_pull_requests("otro-repo", "2026-12-03")
    assert len(responses.calls) == 0


@responses.activate
@pytest.mark.parametrize("bad", ["", "ayer", "2026-13-01", "2026-12-03 OR 1=1", None])
def test_list_pull_requests_rejects_bad_date(cfg, bad):
    with pytest.raises(BitbucketError, match="updated_since inválido"):
        BitbucketClient(cfg).list_pull_requests("refunder-react", bad)
    assert len(responses.calls) == 0


@responses.activate
@pytest.mark.parametrize("bad", [[], ["CLOSED"], ['OPEN" OR 1=1'], "MERGED"])
def test_list_pull_requests_rejects_bad_states(cfg, bad):
    with pytest.raises(BitbucketError):
        BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03", states=bad)
    assert len(responses.calls) == 0


@responses.activate
@pytest.mark.parametrize("bad", [0, -1, True, "10"])
def test_list_pull_requests_rejects_bad_limit(cfg, bad):
    with pytest.raises(BitbucketError, match="limit"):
        BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03", limit=bad)
    assert len(responses.calls) == 0


@responses.activate
def test_list_pull_requests_caps_limit_at_500(cfg):
    page = {"values": [_pr(i) for i in range(50)], "next": f"{PRS_URL}?page=n"}
    responses.add(responses.GET, PRS_URL, json=page)

    out = BitbucketClient(cfg).list_pull_requests("refunder-react", "2026-12-03", limit=1000)

    assert len(out["result"]) == 500
    assert out["truncated"] is True


# --- Tools del servidor ---------------------------------------------------------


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
    cfg = make_config()
    monkeypatch.setattr(module, "_cfg", cfg)
    monkeypatch.setattr(module, "_bitbucket", BitbucketClient(cfg))
    return module


def test_list_repositories_marks_default(server):
    assert server.list_repositories() == [
        {"slug": "refunder-react", "default": True},
        {"slug": "dividend-refund", "default": False},
    ]


def test_list_repositories_errors_without_allowed_repos(server, monkeypatch):
    monkeypatch.setattr(server, "_cfg", make_config(bitbucket_allowed_repos=()))
    assert "BITBUCKET_ALLOWED_REPOS" in server.list_repositories()[0]["error"]


def test_list_pull_requests_tool_returns_error_dict(server):
    result = server.list_pull_requests("no-es-fecha")
    assert "updated_since inválido" in result["error"]


@responses.activate
def test_list_pull_requests_tool_uses_default_repo(server):
    responses.add(responses.GET, PRS_URL, json={"values": [_pr(1)]})

    result = server.list_pull_requests("2026-12-03")

    assert result["repo_slug"] == "refunder-react"
    assert [p["id"] for p in result["result"]] == [1]
