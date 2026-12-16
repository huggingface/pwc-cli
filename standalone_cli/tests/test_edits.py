import json
import stat
from datetime import datetime, timedelta, timezone

import pytest

from pwc_cli.edit_credentials import CredentialStore
from pwc_cli.edit_transport import EditClient, NoRedirect, edit_base_url
from pwc_cli.edits import EditUsageError
from pwc_cli import edits
from pwc_cli.cli import build_parser
from pwc_cli.transport import Client, ResponseError


def test_credential_origin_paper_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    store = CredentialStore("https://paperswithcode.co/api/v1")
    store.save(1, {"paper_id": 1, "access_token": "secret"})
    assert stat.S_IMODE(store.path(1).stat().st_mode) == 0o600
    assert store.load(1)["access_token"] == "secret"
    with pytest.raises(ResponseError):
        store.load(2)
    with pytest.raises(ResponseError):
        CredentialStore("https://other.example/api/v1").load(1)
    store.path(1).chmod(0o644)
    with pytest.raises(ResponseError):
        store.load(1)


def test_credentials_work_without_posix_ownership_apis(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("pwc_cli.edit_credentials.POSIX", False)
    monkeypatch.delattr("os.getuid")
    monkeypatch.delattr("os.O_NOFOLLOW")
    store = CredentialStore("https://paperswithcode.co/api/v1")
    store.root.mkdir(parents=True, mode=0o777)
    store.root.chmod(0o777)
    store.save(1, {"paper_id": 1, "access_token": "secret"})
    store.path(1).chmod(0o666)
    assert store.load(1)["access_token"] == "secret"


def test_credential_load_rejects_symlinks(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    store = CredentialStore("https://paperswithcode.co/api/v1")
    store.save(1, {"paper_id": 1, "access_token": "secret"})
    store.path(1).rename(tmp_path / "elsewhere.json")
    store.path(1).symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(ResponseError, match="symbolic link"):
        store.load(1)


def test_edit_transport_rejects_unsafe_origins_and_redirects():
    for url in (
        "http://example.org/api/v1",
        "https://user:pass@example.org/api/v1",
        "https://example.org/api?token=secret",
    ):
        with pytest.raises(ResponseError):
            edit_base_url(url)
    assert edit_base_url("http://127.0.0.1:8989/api/v1").startswith("http:")
    assert (
        NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example")
        is None
    )


def test_submit_omits_reference_material_and_keeps_retry_key(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    client = Client()
    store = CredentialStore(client.base_url)
    store.save(
        1,
        {
            "paper_id": 1,
            "access_token": "top-secret",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        },
    )
    document = {
        "paper_id": 1,
        "version": "a" * 64,
        "idempotency_key": "stable-key",
        "current": {"private_reference": True},
        "operations": [{"section": "tasks", "payload": {"task_ids": [3]}}],
    }
    path = tmp_path / "edits.json"
    path.write_text(json.dumps(document))
    calls = []

    def request(self, method, endpoint, payload=None):
        calls.append((method, endpoint, payload))
        return {"status": "published"}

    monkeypatch.setattr(EditClient, "request", request)
    args = build_parser().parse_args(
        ["paper", "edit", "submit", "1", "--file", str(path)]
    )
    assert edits.edit(args, client) == 0
    assert calls[0][2]["idempotency_key"] == "stable-key"
    assert "current" not in calls[0][2]
    assert "top-secret" not in capsys.readouterr().out
    document["paper_id"] = 2
    path.write_text(json.dumps(document))
    with pytest.raises(EditUsageError):
        edits.edit(args, client)
    assert len(calls) == 1


def test_login_requires_browser_approval_and_never_prints_token(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    responses = iter(
        [
            {
                "device_code": "device-secret",
                "verification_path": "/authorize-paper-edit/abc",
                "user_code": "ABC",
                "expires_in": 600,
                "interval": 5,
            },
            {"status": "authorization_pending"},
            {
                "status": "authorized",
                "paper_id": 1,
                "username": "alice",
                "access_token": "access-secret",
                "expires_at": (
                    datetime.now(timezone.utc) + timedelta(hours=1)
                ).isoformat(),
            },
        ]
    )
    monkeypatch.setattr(EditClient, "request", lambda *a, **kw: next(responses))
    monkeypatch.setattr(edits.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        edits.webbrowser, "open", lambda _: pytest.fail("no-browser ignored")
    )
    args = build_parser().parse_args(["auth", "login", "--paper", "1", "--no-browser"])
    assert edits.auth(args, Client()) == 0
    output = capsys.readouterr()
    assert "access-secret" not in output.out + output.err
    assert "device-secret" not in output.out + output.err
    assert CredentialStore(Client().base_url).load(1)["access_token"] == "access-secret"


def _preview_args(tmp_path, monkeypatch, response, *extra):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    client = Client()
    CredentialStore(client.base_url).save(
        1,
        {
            "paper_id": 1,
            "access_token": "top-secret",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        },
    )
    path = tmp_path / "edits.json"
    path.write_text(json.dumps({"paper_id": 1, "operations": []}))
    monkeypatch.setattr(EditClient, "request", lambda *_args, **_kwargs: response)
    args = build_parser().parse_args(
        ["paper", "edit", "preview", "1", "--file", str(path), *extra]
    )
    return args, client


PREVIEW = {
    "status": "preview",
    "before": {
        "sections": {
            "tasks": [{"task_id": 1}, {"task_id": 2}],
            "x_threads": [
                {"url": "https://x.com/a/status/1"},
                {"url": "https://x.com/a/status/2"},
            ],
            "hf_artifacts": {"hf_models": [], "hf_datasets": [], "hf_spaces": []},
        },
        "evaluations": [
            {
                "id": 7,
                "model_name": "Big",
                "task_id": 3,
                "dataset_id": 4,
                "metrics": {"Accuracy": 48.0},
                "best_metric": "Accuracy",
                "uses_additional_data": True,
                "methodology": "Table 2",
            }
        ],
    },
    "after": {
        "sections": {
            "tasks": [{"task_id": 1}, {"task_id": 5}],
            "x_threads": [
                {"url": "https://x.com/a/status/2"},
                {"url": "https://x.com/a/status/1"},
            ],
            "hf_artifacts": {
                "hf_models": ["https://huggingface.co/o/m"],
                "hf_datasets": [],
                "hf_spaces": [],
            },
        },
        "evaluations": [
            {
                "id": 7,
                "model_name": "Big",
                "task_id": 3,
                "dataset_id": 4,
                "metrics": {"Accuracy": 48.0, "Non-Lin Score": 25.5},
                "best_metric": "Accuracy",
                "uses_additional_data": False,
                "methodology": "Table 2",
            },
            {
                "id": 8,
                "paper_id": 1,
                "model_name": "Small",
                "task_id": 3,
                "dataset_id": 4,
                "uses_additional_data": False,
                "harness": None,
                "metrics": {"Accuracy": 37.8},
                "best_metric": "Accuracy",
            },
        ],
    },
}


def test_preview_prints_compact_diff_of_changed_fields(tmp_path, monkeypatch, capsys):
    args, client = _preview_args(tmp_path, monkeypatch, PREVIEW)
    assert edits.edit(args, client) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:15] == [
        "Preview of paper 1:",
        "tasks",
        "  - task_id=2",
        "  + task_id=5",
        "x_threads",
        "  ~ reordered",
        "hf_artifacts",
        "  + hf_models: https://huggingface.co/o/m",
        "evaluations",
        "  ~ 7 · Big · task 3 · dataset 4",
        "      metrics.Non-Lin Score: (unset) -> 25.5",
        "      uses_additional_data: true -> false",
        "  + new · Small · task 3 · dataset 4",
        '      metrics: {"Accuracy": 37.8}',
        "      best_metric: Accuracy",
    ]
    assert "      uses_additional_data: false" in lines
    assert not any("harness" in line or "methodology" in line for line in lines)
    assert "Nothing was published." in lines[-2]
    assert "top-secret" not in "\n".join(lines)


def test_preview_json_keeps_full_snapshots(tmp_path, monkeypatch, capsys):
    args, client = _preview_args(tmp_path, monkeypatch, PREVIEW, "--json")
    assert edits.edit(args, client) == 0
    assert json.loads(capsys.readouterr().out) == PREVIEW


def test_preview_without_changes_says_so(tmp_path, monkeypatch, capsys):
    unchanged = {
        "status": "preview",
        "before": PREVIEW["before"],
        "after": PREVIEW["before"],
    }
    args, client = _preview_args(tmp_path, monkeypatch, unchanged)
    assert edits.edit(args, client) == 0
    assert (
        capsys.readouterr().out
        == "Preview of paper 1: no changes. Nothing was published.\n"
    )
