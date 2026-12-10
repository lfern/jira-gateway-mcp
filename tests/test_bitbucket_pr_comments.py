from urllib.parse import parse_qs, urlparse

import pytest
import responses

from gateway.bitbucket_client import BitbucketClient, BitbucketError
from tests.conftest import make_config

COMMENTS_URL = (
    "https://api.bitbucket.org/2.0/repositories/dividend-refund/refunder-react/pullrequests/42/comments"
)


def _comment(cid, created_on, text="ok", **extra):
    body = {
        "id": cid,
        "created_on": created_on,
        "updated_on": created_on,
        "content": {"raw": text, "markup": "markdown", "html": f"<p>{text}</p>"},
        "user": {"display_name": "Ana", "account_id": "557058:ana"},
        "deleted": False,
        "pending": False,
        "links": {"html": {"href": f"https://bitbucket.org/x/y/pull-requests/42/_/diff#comment-{cid}"}},
    }
    body.update(extra)
    return body


@responses.activate
def test_list_pr_comments_output_and_filters(cfg):
    responses.add(
        responses.GET,
        COMMENTS_URL,
        json={
            "values": [
                _comment(3, "2026-12-10T10:00:00+00:00", "respuesta", parent={"id": 1}),
                _comment(1, "2026-12-10T09:00:00+00:00", "¿por qué este cambio?",
                         inline={"path": "src/app.py", "from": None, "to": 12},
                         resolution={"type": "comment_resolution"}),
                _comment(2, "2026-12-10T09:30:00+00:00", "", deleted=True),
                _comment(4, "2026-12-10T11:00:00+00:00", "borrador", pending=True),
            ]
        },
    )

    out = BitbucketClient(cfg).list_pull_request_comments("refunder-react", 42)

    assert parse_qs(urlparse(responses.calls[0].request.url).query) == {"pagelen": ["100"]}
    assert out["repo_slug"] == "refunder-react"
    assert out["pr_id"] == 42
    assert out["truncated"] is False
    assert [c["id"] for c in out["comments"]] == [1, 3]
    first, reply = out["comments"]
    assert first == {
        "id": 1,
        "author": "Ana",
        "created_on": "2026-12-10T09:00:00+00:00",
        "updated_on": "2026-12-10T09:00:00+00:00",
        "body": "¿por qué este cambio?",
        "parent_id": None,
        "inline": {"path": "src/app.py", "from": None, "to": 12},
        "resolved": True,
        "url": "https://bitbucket.org/x/y/pull-requests/42/_/diff#comment-1",
    }
    assert reply["parent_id"] == 1
    assert reply["inline"] is None
    assert reply["resolved"] is False


@responses.activate
def test_list_pr_comments_follows_next(cfg):
    page2 = COMMENTS_URL + "?page=2&pagelen=100"
    responses.add(responses.GET, COMMENTS_URL,
                  json={"values": [_comment(1, "2026-12-10T09:00:00+00:00")], "next": page2})
    responses.add(responses.GET, page2, json={"values": [_comment(2, "2026-12-10T09:05:00+00:00")]})

    out = BitbucketClient(cfg).list_pull_request_comments("refunder-react", 42)

    assert [c["id"] for c in out["comments"]] == [1, 2]
    assert out["truncated"] is False
    assert len(responses.calls) == 2


@responses.activate
def test_list_pr_comments_truncates_after_max_pages(cfg):
    for page in range(1, 6):
        url = COMMENTS_URL if page == 1 else f"{COMMENTS_URL}?page={page}"
        responses.add(
            responses.GET,
            url,
            json={"values": [_comment(page, f"2026-12-10T0{page}:00:00+00:00")],
                  "next": f"{COMMENTS_URL}?page={page + 1}"},
        )

    out = BitbucketClient(cfg).list_pull_request_comments("refunder-react", 42)

    assert len(responses.calls) == 5
    assert out["truncated"] is True
    assert len(out["comments"]) == 5


@pytest.mark.parametrize("bad", [0, -3, "42", True])
def test_list_pr_comments_rejects_bad_pr_id_without_http_call(cfg, bad):
    with pytest.raises(BitbucketError, match="pr_id"):
        BitbucketClient(cfg).list_pull_request_comments("refunder-react", bad)


def test_list_pr_comments_rejects_repo_outside_allowlist(cfg):
    with pytest.raises(BitbucketError, match="no permitido"):
        BitbucketClient(cfg).list_pull_request_comments("otro-repo", 42)


@responses.activate
def test_list_pr_comments_404_surfaces_message_without_token(cfg):
    responses.add(responses.GET, COMMENTS_URL,
                  json={"type": "error", "error": {"message": "Pull request not found"}}, status=404)

    with pytest.raises(BitbucketError) as exc_info:
        BitbucketClient(cfg).list_pull_request_comments("refunder-react", 42)

    assert "404" in str(exc_info.value)
    assert "Pull request not found" in str(exc_info.value)
    assert make_config().bitbucket_api_token not in str(exc_info.value)
