"""scripts/render_diff.py (D-051). No network, git or helm: GitHub is an httpx.MockTransport."""

import importlib.util
from pathlib import Path

import httpx
import pytest

_spec = importlib.util.spec_from_file_location(
    "render_diff", Path(__file__).resolve().parents[1] / "render_diff.py"
)
rd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rd)

REG = "acrfake.azurecr.io"


def ref(name="api", char="a", registry=REG):
    return f"{registry}/gyazo-{name}@sha256:{char * 64}"


def rendered(api=None, worker=None, replicas=1):
    return f"""---
# Source: gyazo/templates/api.yaml
kind: Deployment
spec:
  replicas: {replicas}
  template:
    spec:
      containers:
        - name: api
          image: {api or ref()}
---
kind: CronJob
spec:
  containers:
    - image: {worker or ref("worker")}
"""


def test_images_finds_every_image_key():
    assert rd.images(rendered()) == {ref(), ref("worker")}
    assert rd.images("") == set()


@pytest.mark.parametrize(
    ("new", "kind"),
    [
        (rendered(), "none"),
        (rendered(api=ref(char="b")), "digests"),
        (rendered(api=ref(char="b"), worker=ref("worker", "b")), "digests"),
        (rendered(replicas=2), "other"),
        (rendered(api=ref(char="b"), replicas=2), "other"),
        (rendered(api=ref(registry="acrother.azurecr.io")), "other"),
        (rendered(api=ref("worker")), "other"),
        (rendered(api=f"{REG}/gyazo-api:latest"), "other"),
        (rendered() + f"---\nkind: Job\nimage: {ref()}\n", "other"),
        (rendered().replace("kind: CronJob", "kind: CronJob # x"), "other"),
        ("", "other"),
    ],
)
def test_classify(new, kind):
    assert rd.classify(rendered(), new) == kind


RUN = {
    "path": ".github/workflows/build.yml",
    "event": "push",
    "head_branch": "main",
    "head_sha": "c" * 40,
}


def pushed_by(image, *, run=None, conclusion="success", log=None, log_status=200, merged=True):
    log = f"2026-12-17T13:22:15.2Z pushed {ref()}\n" if log is None else log

    def handler(request):
        path = request.url.path
        if request.url.host == "blob.example":
            assert "authorization" not in request.headers  # the token stays with GitHub
            return httpx.Response(log_status, text=log)
        assert request.headers["authorization"] == "Bearer fake"
        if path == "/repos/o/r/actions/runs/7":
            return httpx.Response(200, json=RUN | (run or {}))
        if path == "/repos/o/r/actions/runs/7/jobs":
            jobs = [
                {"id": i, "name": f"push to ACR ({n})", "conclusion": conclusion}
                for i, n in enumerate(("api", "worker"))
            ]
            return httpx.Response(200, json={"jobs": jobs})
        if path == "/repos/o/r/actions/jobs/0/logs":
            return httpx.Response(302, headers={"location": "https://blob.example/log"})
        if path == "/repos/o/r/actions/jobs/1/logs":
            return httpx.Response(200, text="nothing here\n")
        return httpx.Response(404)

    with httpx.Client(
        base_url="https://api.github.com",
        headers={"Authorization": "Bearer fake"},
        follow_redirects=True,
        transport=httpx.MockTransport(handler),
    ) as client:
        run_id = "7" if run != "missing" else "8"
        return rd.pushed_by(run_id, image, client=client, repo="o/r", merged=lambda sha: merged)


def test_pushed_by_accepts_the_digest_in_the_log():
    assert pushed_by(ref()) is None
    assert pushed_by(ref(), run={"event": "workflow_dispatch"}) is None


@pytest.mark.parametrize(
    ("image", "kwargs", "reason"),
    [
        (ref(char="0"), {}, "different"),
        (ref("worker"), {}, "different"),  # api's digest, pinned for the worker
        (ref("smoke"), {}, "no successful job"),
        (ref(registry="acrother.azurecr.io"), {}, "different"),
        (ref(), {"log": f"2026Z pushed {ref()}x\n2026Z echo pushed {ref()}\n"}, "different"),
        (ref(), {"conclusion": "failure"}, "no successful job"),
        (ref(), {"log_status": 410}, "90 days"),
        (ref(), {"run": "missing"}, "doesn't exist"),
        (ref(), {"run": {"event": "pull_request"}}, "not a run of build.yml on main"),
        (ref(), {"run": {"head_branch": "x"}}, "not a run of build.yml on main"),
        (ref(), {"run": {"path": ".github/workflows/x.yml"}}, "not a run of build.yml on main"),
        (ref(), {"merged": False}, "not a run of build.yml on main"),
    ],
)
def test_pushed_by_refuses(image, kwargs, reason):
    assert reason in pushed_by(image, **kwargs)


def test_pushed_by_raises_on_an_api_error():
    with pytest.raises(httpx.HTTPStatusError):
        pushed_by(ref(), log_status=500)


def test_check_image():
    def never(run_id, image):
        raise AssertionError("no lookup expected")

    assert rd.check_image(ref(), {ref()}, ["7"], never)[0]  # revert: no API call
    assert not rd.check_image("docker.io/library/nginx:latest", set(), ["7"], never)[0]
    assert not rd.check_image(ref(), set(), [], never)[0]
    ok, why = rd.check_image(ref(), set(), ["7", "8"], lambda r, _: None if r == "8" else "no")
    assert ok
    assert "8" in why
    assert rd.check_image(ref(), set(), ["7"], lambda r, _: "nope") == (False, "nope")


def test_history_leaves_out_the_digest_of_experiment_4(monkeypatch):
    values = {
        "new": f"images: {{registry: {REG}, api: {{digest: 'sha256:{'0' * 64}'}}, "
        f"worker: {{digest: 'sha256:{'a' * 64}'}}, smoke: {{digest: 'sha256:{'a' * 64}'}}}}",
        "old": f"images: {{registry: {REG}, api: {{digest: 'sha256:{'b' * 64}'}}, "
        f"worker: {{digest: 'sha256:{'a' * 64}'}}, smoke: {{digest: 'sha256:{'a' * 64}'}}}}",
    }
    monkeypatch.setattr(rd, "git", lambda *args: b"new\nold\n")
    monkeypatch.setattr(rd, "show", lambda rev, path: values[rev])
    assert rd.deployed_before("base") == {ref(char="b"), ref("worker"), ref("smoke")}


def test_report_keeps_pr_text_inside_its_fence():
    text = rd.report("other", [("evil|`x`\n", False, "why")], "", "+```\n+**fake verdict**\n")
    assert "````diff\n+```\n+**fake verdict**\n````" in text
    assert "| `evil??x??` | **NO**: why |" in text


def test_report_never_calls_an_unproven_image_a_candidate():
    assert "class 4 candidate" in rd.report("digests", [(ref(), True, "why")], "", "")
    text = rd.report("digests", [(ref(), False, "why")], "", "")
    assert "Don't merge" in text
    assert "candidate" not in text


def test_argo_values_match_the_real_application():
    app = Path(__file__).resolve().parents[2] / rd.APPLICATION
    assert rd.argo_values(app.read_text(encoding="utf-8"))["smoke"] == {"postSyncHook": True}
    assert rd.argo_values(None) == {}
