import json

import pytest
import responses

from gateway.bitbucket_client import (
    BitbucketClient,
    BitbucketError,
    validate_build_number,
    validate_log_lines,
    validate_log_step,
    validate_pipeline_pattern,
    validate_ref_type,
)
from tests.conftest import make_config


def _pipeline_body(build_number=7, state_name="PENDING", result_name=None):
    state = {"name": state_name}
    if result_name:
        state["result"] = {"name": result_name}
    return {
        "uuid": "{pipeline-uuid}",
        "build_number": build_number,
        "state": state,
    }


# --- Validación de pattern/ref_type/build_number -----------------------------


def test_validate_pipeline_pattern_accepts_allowed(cfg):
    validate_pipeline_pattern("sello-version-pre", cfg)  # no debe lanzar


def test_validate_pipeline_pattern_rejects_unlisted(cfg):
    with pytest.raises(BitbucketError, match="no permitido"):
        validate_pipeline_pattern("deploy-a-mano", cfg)


def test_validate_pipeline_pattern_rejects_when_allowlist_empty():
    cfg = make_config(bitbucket_allowed_pipelines=())
    with pytest.raises(BitbucketError, match="BITBUCKET_ALLOWED_PIPELINES"):
        validate_pipeline_pattern("sello-version-pre", cfg)


@pytest.mark.parametrize("bad", ["", "con espacios", "../escape", "a" * 101])
def test_validate_pipeline_pattern_rejects_bad_format(cfg, bad):
    with pytest.raises(BitbucketError):
        validate_pipeline_pattern(bad, cfg)


@pytest.mark.parametrize("good", ["branch", "tag"])
def test_validate_ref_type_accepts_branch_and_tag(good):
    validate_ref_type(good)  # no debe lanzar


@pytest.mark.parametrize("bad", ["commit", "", "Branch"])
def test_validate_ref_type_rejects_others(bad):
    with pytest.raises(BitbucketError):
        validate_ref_type(bad)


def test_validate_build_number_accepts_positive_int():
    assert validate_build_number(7) == 7


@pytest.mark.parametrize("bad", [0, -1, "7", True])
def test_validate_build_number_rejects_bad_values(bad):
    with pytest.raises(BitbucketError):
        validate_build_number(bad)


# --- run_pipeline: payload y respuesta ----------------------------------------


@responses.activate
def test_run_pipeline_builds_expected_payload(cfg):
    client = BitbucketClient(cfg)
    responses.add(
        responses.POST,
        "https://api.bitbucket.org/2.0/repositories/dividend-refund/refunder-react/pipelines/",
        json=_pipeline_body(),
        status=201,
    )

    result = client.run_pipeline(
        repo_slug="refunder-react",
        pattern="sello-version-pre",
        ref_name="pre",
        ref_type="branch",
    )

    sent = json.loads(responses.calls[0].request.body)
    assert sent == {
        "target": {
            "type": "pipeline_ref_target",
            "ref_type": "branch",
            "ref_name": "pre",
            "selector": {"type": "custom", "pattern": "sello-version-pre"},
        }
    }

    assert result == {
        "build_number": 7,
        "uuid": "{pipeline-uuid}",
        "state": "PENDING",
        "url": "https://bitbucket.org/dividend-refund/refunder-react/pipelines/results/7",
    }


def test_run_pipeline_rejects_pattern_outside_allowlist_without_http_call(cfg):
    client = BitbucketClient(cfg)
    with pytest.raises(BitbucketError, match="no permitido"):
        client.run_pipeline(
            repo_slug="refunder-react",
            pattern="deploy-produccion-a-mano",
            ref_name="pre",
            ref_type="branch",
        )


def test_run_pipeline_rejects_bad_ref_type_without_http_call(cfg):
    client = BitbucketClient(cfg)
    with pytest.raises(BitbucketError, match="ref_type"):
        client.run_pipeline(
            repo_slug="refunder-react",
            pattern="sello-version-pre",
            ref_name="pre",
            ref_type="commit",
        )


# --- Traducción de errores -----------------------------------------------------


@responses.activate
def test_run_pipeline_400_surfaces_bitbucket_message(cfg):
    client = BitbucketClient(cfg)
    responses.add(
        responses.POST,
        "https://api.bitbucket.org/2.0/repositories/dividend-refund/refunder-react/pipelines/",
        json={"type": "error", "error": {"message": "No pipeline matching pattern 'sello-version-pre'."}},
        status=400,
    )

    with pytest.raises(BitbucketError, match="No pipeline matching pattern"):
        client.run_pipeline(
            repo_slug="refunder-react",
            pattern="sello-version-pre",
            ref_name="pre",
            ref_type="branch",
        )


@responses.activate
def test_run_pipeline_403_gives_explicit_scope_hint_without_leaking_token(cfg):
    client = BitbucketClient(cfg)
    responses.add(
        responses.POST,
        "https://api.bitbucket.org/2.0/repositories/dividend-refund/refunder-react/pipelines/",
        json={"type": "error", "error": {"message": "You do not have access to this resource."}},
        status=403,
    )

    with pytest.raises(BitbucketError) as exc_info:
        client.run_pipeline(
            repo_slug="refunder-react",
            pattern="sello-version-pre",
            ref_name="pre",
            ref_type="branch",
        )

    message = str(exc_info.value)
    assert "403" in message
    assert "scope" in message.lower() or "pipelines" in message.lower()
    assert cfg.bitbucket_api_token not in message
    assert "Authorization" not in message


@responses.activate
def test_get_pipeline_401_gives_explicit_scope_hint(cfg):
    client = BitbucketClient(cfg)
    responses.add(
        responses.GET,
        "https://api.bitbucket.org/2.0/repositories/dividend-refund/refunder-react/pipelines/7",
        json={"type": "error", "error": {"message": "Unauthorized"}},
        status=401,
    )

    with pytest.raises(BitbucketError, match="401"):
        client.get_pipeline("refunder-react", 7)


# --- get_pipeline: parseo de estado/resultado ----------------------------------

_PIPE_URL = "https://api.bitbucket.org/2.0/repositories/dividend-refund/refunder-react/pipelines"
_STEPS_URL = f"{_PIPE_URL}/%7Bpipeline-uuid%7D/steps/"


def _add_steps(steps=()):
    responses.add(responses.GET, _STEPS_URL, json={"values": list(steps)}, status=200)


def _step(name, state_name="COMPLETED", result_name="SUCCESSFUL", uuid=None, duration=5):
    state = {"name": state_name}
    if result_name:
        state["result"] = {"name": result_name}
    return {"uuid": uuid or "{step-" + name + "}", "name": name, "state": state, "duration_in_seconds": duration}


@responses.activate
def test_get_pipeline_in_progress_has_no_result(cfg):
    client = BitbucketClient(cfg)
    responses.add(
        responses.GET,
        "https://api.bitbucket.org/2.0/repositories/dividend-refund/refunder-react/pipelines/7",
        json=_pipeline_body(build_number=7, state_name="IN_PROGRESS"),
        status=200,
    )
    _add_steps()

    detail = client.get_pipeline("refunder-react", 7)

    assert detail["state"] == "IN_PROGRESS"
    assert detail["result"] is None


@responses.activate
def test_get_pipeline_completed_has_result(cfg):
    client = BitbucketClient(cfg)
    responses.add(
        responses.GET,
        "https://api.bitbucket.org/2.0/repositories/dividend-refund/refunder-react/pipelines/7",
        json=_pipeline_body(build_number=7, state_name="COMPLETED", result_name="SUCCESSFUL"),
        status=200,
    )
    _add_steps([_step("build")])

    detail = client.get_pipeline("refunder-react", 7)

    assert detail["state"] == "COMPLETED"
    assert detail["result"] == "SUCCESSFUL"
    assert detail["url"] == "https://bitbucket.org/dividend-refund/refunder-react/pipelines/results/7"
    assert detail["failed_step"] is None
    assert "warnings" not in detail


# --- get_pipeline: rama, commit, pasos y log del paso fallido ------------------


def test_validate_log_lines_caps_and_rejects():
    assert validate_log_lines(0) == 0
    assert validate_log_lines(80) == 80
    assert validate_log_lines(5000) == 300
    for bad in (-1, "80", True, 1.5):
        with pytest.raises(BitbucketError, match="log_lines"):
            validate_log_lines(bad)


def test_get_pipeline_rejects_bad_log_lines_without_http_call(cfg):
    with pytest.raises(BitbucketError, match="log_lines"):
        BitbucketClient(cfg).get_pipeline("refunder-react", 7, log_lines=-1)


def _failed_pipeline_body(target):
    body = _pipeline_body(build_number=7, state_name="COMPLETED", result_name="FAILED")
    body.update(
        target=target,
        trigger={"name": "PUSH"},
        creator={"display_name": "Ana", "account_id": "557058:ana"},
        created_on="2026-12-10T09:00:00Z",
        completed_on="2026-12-10T09:04:00Z",
        duration_in_seconds=240,
    )
    return body


_REF_TARGET = {
    "type": "pipeline_ref_target",
    "ref_type": "branch",
    "ref_name": "feature/REF-1-x",
    "commit": {"type": "commit", "hash": "abc123def456"},
    "selector": {"type": "branches", "pattern": "feature/*"},
}


@responses.activate
def test_get_pipeline_failed_returns_branch_commit_steps_and_log_tail(cfg):
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=_failed_pipeline_body(_REF_TARGET), status=200)
    _add_steps([
        _step("build"),
        _step("test", result_name="FAILED", uuid="{step-test}"),
        _step("deploy", state_name="NOT_RUN", result_name=None, duration=None),
    ])
    log = "\n".join(f"\x1b[31mlinea {i}\x1b[0m" for i in range(1, 11)).encode()
    responses.add(responses.GET, f"{_PIPE_URL}/%7Bpipeline-uuid%7D/steps/%7Bstep-test%7D/log", body=log, status=206)

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7, log_lines=3)

    assert detail["result"] == "FAILED"
    assert detail["ref_type"] == "branch"
    assert detail["ref_name"] == "feature/REF-1-x"
    assert detail["commit"] == "abc123def456"
    assert detail["selector_type"] == "branches"
    assert detail["pattern"] == "feature/*"
    assert detail["pull_request"] is None
    assert detail["trigger"] == "PUSH"
    assert detail["creator"] == "Ana"
    assert detail["duration_seconds"] == 240
    assert [s["name"] for s in detail["steps"]] == ["build", "test", "deploy"]
    assert detail["steps"][2] == {
        "number": 3, "name": "deploy", "state": "NOT_RUN", "result": None, "duration_seconds": None,
    }
    assert detail["failed_step"] == {
        "name": "test",
        "result": "FAILED",
        "log_tail": "linea 8\nlinea 9\nlinea 10",
    }
    assert "warnings" not in detail
    log_call = responses.calls[2].request
    assert log_call.headers["Range"] == "bytes=-65536"


@responses.activate
def test_get_pipeline_log_tail_drops_cut_first_line_of_long_log(cfg):
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=_failed_pipeline_body(_REF_TARGET), status=200)
    _add_steps([_step("test", result_name="ERROR", uuid="{step-test}")])
    chunk = (b"x" * 100 + b"\n") * 700  # > 64 KiB: el trozo empieza a media línea
    responses.add(responses.GET, f"{_PIPE_URL}/%7Bpipeline-uuid%7D/steps/%7Bstep-test%7D/log", body=chunk, status=200)

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7, log_lines=300)

    lines = detail["failed_step"]["log_tail"].split("\n")
    assert len(lines) == 300
    assert all(line == "x" * 100 for line in lines)
    assert detail["failed_step"]["result"] == "ERROR"


@responses.activate
def test_get_pipeline_log_lines_zero_skips_log_call(cfg):
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=_failed_pipeline_body(_REF_TARGET), status=200)
    _add_steps([_step("test", result_name="FAILED")])

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7, log_lines=0)

    assert detail["failed_step"] == {"name": "test", "result": "FAILED"}
    assert len(responses.calls) == 2


@responses.activate
def test_get_pipeline_empty_log_416_gives_empty_tail(cfg):
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=_failed_pipeline_body(_REF_TARGET), status=200)
    _add_steps([_step("test", result_name="FAILED", uuid="{step-test}")])
    responses.add(responses.GET, f"{_PIPE_URL}/%7Bpipeline-uuid%7D/steps/%7Bstep-test%7D/log", status=416)

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7)

    assert detail["failed_step"]["log_tail"] == ""
    assert "warnings" not in detail


@responses.activate
def test_get_pipeline_pull_request_target(cfg):
    target = {
        "type": "pipeline_pullrequest_target",
        "source": "feature/REF-2-y",
        "destination": "pre",
        "commit": {"hash": "fff000"},
        "pullrequest": {"id": 42},
        "selector": {"type": "pull-requests", "pattern": "**"},
    }
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=_failed_pipeline_body(target), status=200)
    _add_steps([_step("build")])

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7)

    assert detail["ref_type"] == "branch"
    assert detail["ref_name"] == "feature/REF-2-y"
    assert detail["commit"] == "fff000"
    assert detail["pull_request"] == {"id": 42, "source": "feature/REF-2-y", "destination": "pre"}


@responses.activate
def test_get_pipeline_steps_error_still_returns_main_data(cfg):
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=_failed_pipeline_body(_REF_TARGET), status=200)
    responses.add(responses.GET, _STEPS_URL, json={"error": {"message": "boom"}}, status=500)

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7)

    assert detail["commit"] == "abc123def456"
    assert "steps" not in detail
    assert "failed_step" not in detail
    assert "pasos" in detail["warnings"][0]


@responses.activate
def test_get_pipeline_log_error_still_returns_failed_step(cfg):
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=_failed_pipeline_body(_REF_TARGET), status=200)
    _add_steps([_step("test", result_name="FAILED", uuid="{step-test}")])
    responses.add(responses.GET, f"{_PIPE_URL}/%7Bpipeline-uuid%7D/steps/%7Bstep-test%7D/log", status=403)

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7)

    assert detail["failed_step"] == {"name": "test", "result": "FAILED"}
    assert "log" in detail["warnings"][0]
    assert cfg.bitbucket_api_token not in detail["warnings"][0]


# --- get_pipeline: log_step ----------------------------------------------------


def test_validate_log_step():
    assert validate_log_step(None) is None
    assert validate_log_step(2) == 2
    assert validate_log_step(" build ") == "build"
    for bad in (0, -1, True, 1.5, "", "  "):
        with pytest.raises(BitbucketError, match="log_step"):
            validate_log_step(bad)


def _add_log(step_uuid, body):
    responses.add(
        responses.GET, f"{_PIPE_URL}/%7Bpipeline-uuid%7D/steps/%7B{step_uuid}%7D/log", body=body, status=206
    )


@pytest.mark.parametrize("log_step", ["verificar-procesos-pre", "Verificar-Procesos-PRE", 2, "2"])
@responses.activate
def test_get_pipeline_log_step_reads_successful_step(cfg, log_step):
    body = _pipeline_body(build_number=7, state_name="COMPLETED", result_name="SUCCESSFUL")
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=body, status=200)
    _add_steps([_step("build"), _step("verificar-procesos-pre", uuid="{step-verif}")])
    _add_log("step-verif", b"uno\nAVISO: dos\ntres")

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7, log_lines=2, log_step=log_step)

    assert detail["log_step"] == {
        "number": 2,
        "name": "verificar-procesos-pre",
        "result": "SUCCESSFUL",
        "log_tail": "AVISO: dos\ntres",
    }
    assert detail["failed_step"] is None
    assert "warnings" not in detail


@responses.activate
def test_get_pipeline_log_step_reads_only_that_log_when_another_failed(cfg):
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=_failed_pipeline_body(_REF_TARGET), status=200)
    _add_steps([_step("build", uuid="{step-build}"), _step("test", result_name="FAILED")])
    _add_log("step-build", b"ok")

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7, log_step="build")

    assert detail["log_step"]["log_tail"] == "ok"
    assert detail["failed_step"] == {"name": "test", "result": "FAILED"}
    assert len(responses.calls) == 3


@pytest.mark.parametrize(
    "log_step, expected",
    [("nope", "No existe"), (9, "No existe"), ("test", "varios pasos")],
)
@responses.activate
def test_get_pipeline_log_step_unknown_or_ambiguous_warns(cfg, log_step, expected):
    responses.add(responses.GET, f"{_PIPE_URL}/7", json=_failed_pipeline_body(_REF_TARGET), status=200)
    _add_steps([_step("build"), _step("test"), _step("test")])

    detail = BitbucketClient(cfg).get_pipeline("refunder-react", 7, log_step=log_step)

    assert detail["log_step"] is None
    assert len(detail["steps"]) == 3
    assert expected in detail["warnings"][0]
    assert len(responses.calls) == 2
