from __future__ import annotations

import argparse
import importlib.util
import io
import json
import sys
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pwc_cli.cli import UsageError, build_parser, main  # noqa: E402
from pwc_cli.skills import build_skill_md  # noqa: E402
from pwc_cli.transport import (  # noqa: E402
    Client,
    HTTPStatusError,
    Response,
    ResponseError,
)

INSTALLER_SPEC = importlib.util.spec_from_file_location(
    "pwc_cli_installer", ROOT / "install.py"
)
assert INSTALLER_SPEC and INSTALLER_SPEC.loader
installer = importlib.util.module_from_spec(INSTALLER_SPEC)
INSTALLER_SPEC.loader.exec_module(installer)


def test_complete_parser_omits_administrative_commands():
    help_text = build_parser().format_help()
    assert (
        "{search,paper,task,method,conference,organization,framework,benchmark,skills,version,auth}"
        in help_text
    )
    for command in ("add-external", "cron", "embedding", "github-issue"):
        assert command not in help_text
    assert build_parser().parse_args(["paper", "lineage", "list", "2501.1"]).paper
    assert (
        build_parser()
        .parse_args(["paper", "info", "2501.1", "--include-evals"])
        .include_evals
    )
    paper_filters = build_parser().parse_args(
        [
            "paper",
            "list",
            "--task",
            "Image Classification",
            "--method",
            "Vision Transformer",
            "--conference",
            "CVPR 2026",
            "--framework",
            "vLLM",
            "--organization",
            "Qwen",
        ]
    )
    assert paper_filters.task == "Image Classification"
    assert paper_filters.method == "Vision Transformer"
    assert paper_filters.conference == "CVPR 2026"
    assert paper_filters.framework == "vLLM"
    assert paper_filters.organization == "Qwen"
    assert (
        build_parser().parse_args(["task", "--name", "scene-text-recognition"]).name
        == "scene-text-recognition"
    )
    assert build_parser().parse_args(["task", "list", "--area", "Vision"]).area
    assert build_parser().parse_args(["task", "list", "--group-by-area"]).group_by_area
    assert build_parser().parse_args(["method", "list", "--area", "Audio"]).area
    assert build_parser().parse_args(["method", "--name", "Transformer"]).name
    assert build_parser().parse_args(["conference", "list", "--year", "2025"]).year
    assert build_parser().parse_args(["conference", "--name", "CVPR 2025"]).name
    assert build_parser().parse_args(["organization", "--name", "NVIDIA"]).name
    assert (
        build_parser()
        .parse_args(["organization", "list", "--featured-only"])
        .featured_only
    )
    assert build_parser().parse_args(["framework", "--name", "vLLM"]).name
    assert (
        build_parser().parse_args(["framework", "list", "--platform", "gpu"]).platform
        == "gpu"
    )


def test_generated_skill_matches_installed_cli_version_and_commands():
    skill = build_skill_md()

    assert "name: pwc-cli" in skill
    assert "Generated with `pwc v0.5.3`" in skill
    assert "`pwc search QUERY" in skill
    assert "--include-evals" in skill
    assert "[--organization ORGANIZATION]" in skill
    assert "[--author AUTHOR]" in skill
    assert "When the user identifies an author" in skill
    assert "`pwc organization [--name NAME] [--json]`" in skill
    assert "`pwc framework list [--domain DOMAIN]" in skill
    assert "`pwc benchmark --name NAME" in skill
    assert "[--max-parameters SIZE]" in skill
    assert "`pwc skills add" in skill
    assert "Publication date ranges are inclusive" in skill
    assert "must not be later than `--end-date`" in skill


def test_published_skill_documents_x_thread_edits():
    skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")

    assert "x_threads/x_threads" in skill
    assert "authors or their organization" in skill


def test_published_skill_advertises_inclusive_date_ranges():
    skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")

    assert "--start-date YYYY-MM-DD --end-date YYYY-MM-DD" in skill
    assert "--published-after" not in skill
    assert "--time today|week|month|all_time" not in skill
    assert "--max-parameters SIZE" in skill
    assert "inclusive parameter" in skill


def _isolate_skill_dirs(monkeypatch, tmp_path):
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.chdir(project)
    return home, project


def test_skills_add_defaults_to_user_directory(monkeypatch, tmp_path, capsys):
    home, project = _isolate_skill_dirs(monkeypatch, tmp_path)

    assert main(["skills", "add"]) == 0

    skill_file = home / ".agents" / "skills" / "pwc-cli" / "SKILL.md"
    assert skill_file.read_text() == build_skill_md()
    assert not (project / ".agents").exists()
    assert not (home / ".claude").exists()
    captured = capsys.readouterr()
    assert str(skill_file.parent) in captured.out
    assert "add --claude" in captured.err


def test_skills_add_project_installs_in_current_folder(monkeypatch, tmp_path):
    home, project = _isolate_skill_dirs(monkeypatch, tmp_path)

    assert main(["skills", "add", "--project"]) == 0

    assert (project / ".agents" / "skills" / "pwc-cli" / "SKILL.md").is_file()
    assert not (home / ".agents").exists()


def test_skills_add_global_and_claude_uses_user_directories(
    monkeypatch, tmp_path, capsys
):
    home, _project = _isolate_skill_dirs(monkeypatch, tmp_path)

    assert main(["skills", "add", "--global", "--claude"]) == 0

    central = home / ".agents" / "skills" / "pwc-cli"
    claude = home / ".claude" / "skills" / "pwc-cli"
    assert (central / "SKILL.md").is_file()
    assert claude.is_symlink()
    assert claude.resolve() == central
    output = capsys.readouterr().out
    assert str(central) in output
    assert str(claude) in output


def test_skills_add_links_for_claude_inside_claude_code(monkeypatch, tmp_path):
    home, project = _isolate_skill_dirs(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDECODE", "1")

    assert main(["skills", "add"]) == 0
    claude = home / ".claude" / "skills" / "pwc-cli"
    assert claude.resolve() == home / ".agents" / "skills" / "pwc-cli"

    assert main(["skills", "add", "--project"]) == 0
    claude = project / ".claude" / "skills" / "pwc-cli"
    assert claude.resolve() == project / ".agents" / "skills" / "pwc-cli"


def test_skills_add_copies_for_claude_when_symlinks_are_refused(
    monkeypatch, tmp_path, capsys
):
    home, _project = _isolate_skill_dirs(monkeypatch, tmp_path)

    def refuse(*_args, **_kwargs):
        raise OSError(1314, "A required privilege is not held by the client")

    monkeypatch.setattr(Path, "symlink_to", refuse)

    assert main(["skills", "add", "--claude"]) == 0
    central = home / ".agents" / "skills" / "pwc-cli"
    claude = home / ".claude" / "skills" / "pwc-cli"
    assert not claude.is_symlink()
    assert (claude / "SKILL.md").read_text() == (central / "SKILL.md").read_text()
    captured = capsys.readouterr()
    assert f"Copied 'pwc-cli' for Claude to {claude}" in captured.out
    assert "pwc skills add --force" in captured.err

    (claude / "SKILL.md").write_text("stale copy")
    assert main(["skills", "add", "--claude"]) == 2
    assert main(["skills", "add", "--claude", "--force"]) == 0
    assert (claude / "SKILL.md").read_text() == build_skill_md()


def test_skills_add_protects_existing_install_and_force_replaces_it(
    monkeypatch, tmp_path, capsys
):
    home, _project = _isolate_skill_dirs(monkeypatch, tmp_path)
    existing = home / ".agents" / "skills" / "pwc-cli"
    existing.mkdir(parents=True)
    (existing / "old.txt").write_text("keep unless forced")

    assert main(["skills", "add"]) == 2
    assert (existing / "old.txt").is_file()
    assert "rerun with --force" in capsys.readouterr().err

    assert main(["skills", "add", "--force"]) == 0
    assert not (existing / "old.txt").exists()
    assert (existing / "SKILL.md").is_file()


def test_skills_add_supports_custom_harness_directory_and_rejects_mixed_scope(
    monkeypatch, tmp_path, capsys
):
    _isolate_skill_dirs(monkeypatch, tmp_path)
    custom = tmp_path / "agent-skills"

    assert main(["skills", "add", "--dest", str(custom)]) == 0
    assert (custom / "pwc-cli" / "SKILL.md").is_file()

    assert main(["skills", "add", "--dest", str(custom), "--global"]) == 2
    assert "--dest cannot be combined" in capsys.readouterr().err
    assert main(["skills", "add", "--dest", str(custom), "--project"]) == 2
    assert "--dest cannot be combined" in capsys.readouterr().err
    assert main(["skills", "add", "--global", "--project"]) == 2
    assert "--global cannot be combined" in capsys.readouterr().err


def test_installer_downloads_from_this_repository_release_origin():
    source = (ROOT / "install.py").read_text()
    assert "github.com/huggingface/pwc-cli/releases/download" in source
    assert "github.com/paperswithcode/paperswithcode.co" not in source


def test_installer_version_pin_is_optional_and_explicit_pin_skips_lookup(monkeypatch):
    assert installer.parse_args([]).version is None
    monkeypatch.setattr(
        installer, "_open", lambda _url: (_ for _ in ()).throw(AssertionError())
    )
    assert installer.resolve_version("1.2.3", "unused") == "1.2.3"


def test_installer_resolves_valid_latest_release_tag(monkeypatch):
    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    monkeypatch.setattr(
        installer,
        "_open",
        lambda _url: Response(b'{"tag_name": "pwc-cli-1.2.3"}'),
    )
    assert installer.resolve_version(None, "https://example.test/latest") == "1.2.3"


def test_installer_release_lookup_network_error_is_one_line_exit_3(monkeypatch, capsys):
    monkeypatch.setattr(
        installer.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            urllib.error.URLError("offline\nnow")
        ),
    )
    assert installer.main([]) == 3
    assert capsys.readouterr().err == "pwc installer: network error: offline now\n"


def test_installer_artifact_and_checksum_network_errors_exit_3(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(installer.platform, "system", lambda: "Linux")
    monkeypatch.setattr(installer.platform, "machine", lambda: "x86_64")

    monkeypatch.setattr(
        installer,
        "_download",
        lambda *_args: (_ for _ in ()).throw(installer.NetworkError("artifact")),
    )
    assert installer.main(["--version", "1.2.3", "--prefix", str(tmp_path)]) == 3
    assert capsys.readouterr().err == "pwc installer: network error: artifact\n"

    monkeypatch.setattr(
        installer, "_download", lambda _url, destination: destination.write_bytes(b"x")
    )
    monkeypatch.setattr(
        installer,
        "_read_checksum",
        lambda *_args: (_ for _ in ()).throw(installer.NetworkError("checksum")),
    )
    assert installer.main(["--version", "1.2.3", "--prefix", str(tmp_path)]) == 3
    assert capsys.readouterr().err == "pwc installer: network error: checksum\n"


def test_installer_installs_windows_exe_and_runs_it(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(installer.platform, "system", lambda: "Windows")
    monkeypatch.setattr(installer.platform, "machine", lambda: "AMD64")
    downloads = []

    def download(url, destination):
        downloads.append(url)
        destination.write_bytes(b"exe")

    monkeypatch.setattr(installer, "_download", download)
    monkeypatch.setattr(
        installer,
        "_read_checksum",
        lambda _url: installer.hashlib.sha256(b"exe").hexdigest(),
    )
    monkeypatch.setattr(installer, "report_path", lambda _directory: None)
    commands = []
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda command, check: commands.append(command) or argparse.Namespace(returncode=0),
    )
    monkeypatch.setattr(
        installer.os, "execv", lambda *_args: pytest.fail("execv on Windows")
    )

    assert installer.main(["--version", "1.2.3", "--prefix", str(tmp_path)]) == 0
    assert downloads == [
        (
            "https://github.com/huggingface/pwc-cli/releases/download/"
            "pwc-cli-1.2.3/pwc-1.2.3-windows-x86_64.exe"
        )
    ]
    destination = tmp_path / "bin" / "pwc.exe"
    assert destination.read_bytes() == b"exe"
    assert commands == [[str(destination), "version"]]


def test_installer_windows_path_instruction_uses_powershell(tmp_path, capsys):
    bin_directory = tmp_path / ".local" / "bin"
    installer.report_path(bin_directory, "/usr/bin", windows=True)
    assert capsys.readouterr().err == (
        f"warning: {bin_directory} is not on PATH\n"
        "Run this in PowerShell, then open a new terminal: "
        "[Environment]::SetEnvironmentVariable('Path', "
        "[Environment]::GetEnvironmentVariable('Path', 'User') + "
        f"';{bin_directory.resolve()}', 'User')\n"
    )


def test_installer_reports_path_and_persistent_instruction(tmp_path, capsys):
    bin_directory = tmp_path / ".local" / "bin"
    installer.report_path(bin_directory, f"/usr/bin:{bin_directory}")
    captured = capsys.readouterr()
    assert captured.out == f"{bin_directory} is on PATH\n"
    assert captured.err == ""

    installer.report_path(bin_directory, "/usr/bin")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        f"warning: {bin_directory} is not on PATH\n"
        f'Add this to ~/.profile: export PATH={bin_directory}:"$PATH"\n'
    )


def test_installer_default_path_instruction_uses_expandable_home(capsys):
    installer.report_path(Path.home() / ".local" / "bin", "/usr/bin")
    assert capsys.readouterr().err == (
        "warning: ~/.local/bin is not on PATH\n"
        'Add this to ~/.profile: export PATH="$HOME/.local/bin:$PATH"\n'
    )


def test_installer_replaces_binary_atomically(tmp_path):
    artifact = tmp_path / "artifact"
    artifact.write_bytes(b"new executable")
    destination = tmp_path / "bin" / "pwc"
    destination.parent.mkdir()
    destination.write_bytes(b"old executable")

    installer._install_atomically(artifact, destination)

    assert destination.read_bytes() == b"new executable"
    assert destination.stat().st_mode & 0o111
    assert list(destination.parent.iterdir()) == [destination]


def test_benchmark_limit_alias_preserves_page_size_destination():
    parser = build_parser()
    assert parser.parse_args(["benchmark", "list", "--limit", "7"]).page_size == 7
    assert parser.parse_args(["benchmark", "list", "--page-size", "8"]).page_size == 8


def test_paper_list_forwards_composable_catalog_filters(monkeypatch):
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            return Response(
                b'{"count":1,"results":[{"arxiv_id":"2501.00001","title":"T"}],'
                b'"applied_filters":'
                b'{"task":"Image Classification","method":"Vision Transformer",'
                b'"conference":"CVPR 2026","framework":"vLLM",'
                b'"organization":"Qwen","authors":['
                b'{"id":"264","name":"Kaiming He","hf_username":null},'
                b'{"id":"26405","name":"Yilun Du","hf_username":"yilundu"}]}}',
                {},
            )

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert (
        main(
            [
                "paper",
                "list",
                "--task",
                "Image Classification",
                "--method",
                "Vision Transformer",
                "--conference",
                "CVPR 2026",
                "--framework",
                "vLLM",
                "--organization",
                "Qwen",
                "--author",
                "Kaiming He",
                "--author",
                "@yilundu",
            ]
        )
        == 0
    )
    assert calls == [
        (
            "papers/",
            {
                "page": 1,
                "page_size": 20,
                "search": None,
                "start_date": None,
                "end_date": None,
                "task": "Image Classification",
                "method": "Vision Transformer",
                "conference": "CVPR 2026",
                "framework": "vLLM",
                "organization": "Qwen",
                "author": ["Kaiming He", "@yilundu"],
                "latest_only": True,
                "order_by": "trending",
                "order_dir": "desc",
                "include_resources": False,
            },
        )
    ]


def test_paper_list_rejects_more_than_ten_authors_before_request(monkeypatch, capsys):
    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            raise AssertionError("author limit must be checked before the request")

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    arguments = ["paper", "list"]
    for author_id in range(1, 12):
        arguments.extend(("--author", str(author_id)))

    assert main(arguments) == 2
    assert "at most 10 author filters" in capsys.readouterr().err.lower()


def test_search_and_paper_list_forward_inclusive_date_ranges(monkeypatch):
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            return Response(
                b'{"count":0,"results":[],"applied_filters":'
                b'{"start_date":"2026-08-01","end_date":"2026-08-21"}}',
                {},
            )

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert (
        main(
            [
                "search",
                "date filtering",
                "--start-date",
                "2026-08-01",
                "--end-date",
                "2026-08-21",
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "paper",
                "list",
                "--start-date",
                "2026-08-01",
                "--end-date",
                "2026-08-21",
            ]
        )
        == 0
    )

    assert calls[0][1]["start_date"].isoformat() == "2026-08-01"
    assert calls[0][1]["end_date"].isoformat() == "2026-08-21"
    assert calls[1][1]["start_date"].isoformat() == "2026-08-01"
    assert calls[1][1]["end_date"].isoformat() == "2026-08-21"


def test_date_range_rejects_an_end_before_its_start(capsys):
    assert (
        main(
            [
                "search",
                "date filtering",
                "--start-date",
                "2026-08-21",
                "--end-date",
                "2026-08-01",
            ]
        )
        == 2
    )
    assert "start date must be on or before end date" in capsys.readouterr().err


def test_paper_list_rejects_server_that_does_not_confirm_filters(monkeypatch, capsys):
    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            return Response(b'{"count":20,"results":[]}', {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "list", "--organization", "Qwen"]) == 4
    assert "server must be upgraded" in capsys.readouterr().err


def test_paper_list_rejects_server_that_does_not_confirm_authors(monkeypatch, capsys):
    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            return Response(b'{"count":20,"results":[],"applied_filters":{}}', {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "list", "--author", "Kaiming He"]) == 4
    assert "did not confirm" in capsys.readouterr().err


def test_paper_list_rejects_partial_author_confirmation(monkeypatch, capsys):
    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            return Response(
                b'{"count":0,"results":[],"applied_filters":{"authors":['
                b'{"id":"264","name":"Kaiming He","hf_username":null}]}}',
                {},
            )

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert (
        main(
            [
                "paper",
                "list",
                "--author",
                "Kaiming He",
                "--author",
                "@yilundu",
            ]
        )
        == 4
    )
    assert "did not confirm" in capsys.readouterr().err


def test_paper_list_accepts_canonical_confirmation_for_zero_padded_id(
    monkeypatch, capsys
):
    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            return Response(
                b'{"count":0,"results":[],"applied_filters":{"authors":['
                b'{"id":"264","name":"Kaiming He","hf_username":null}]}}',
                {},
            )

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "list", "--author", "000264"]) == 0
    assert capsys.readouterr().err == ""


def test_paper_list_reports_ambiguous_author_as_usage_error(monkeypatch, capsys):
    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            raise HTTPStatusError(
                409,
                json.dumps(
                    {
                        "detail": {
                            "code": "ambiguous_author",
                            "reference": "Alex Kim",
                            "candidates": [
                                {
                                    "id": "41",
                                    "name": "Alex Kim",
                                    "hf_username": "alex-one",
                                },
                                {
                                    "id": "72",
                                    "name": "Alex Kim",
                                    "hf_username": None,
                                },
                            ],
                        }
                    }
                ),
            )

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "list", "--author", "Alex Kim"]) == 2
    error = capsys.readouterr().err
    assert "Alex Kim is ambiguous" in error
    assert "--author 41" in error
    assert "@alex-one" in error
    assert "--author 72" in error


def test_benchmark_detail_parser_matches_requested_command_shape():
    args = build_parser().parse_args(
        [
            "benchmark",
            "--name",
            "SWE-Bench Pro",
            "--limit",
            "5",
            "--require-metrics",
            "Resolved,Latency",
            "--min",
            "Resolved=50",
            "--max",
            "Latency=2.5",
            "--sort",
            "Resolved:desc",
            "--pareto",
            "Resolved:higher,Latency:lower",
            "--max-parameters",
            "3B",
        ]
    )

    assert args.name == "SWE-Bench Pro"
    assert args.limit == 5
    assert args.require_metrics == ("Resolved", "Latency")
    assert args.minimum_metrics == [("Resolved", 50)]
    assert args.maximum_metrics == [("Latency", 2.5)]
    assert args.sort_metric == ("Resolved", "desc")
    assert args.pareto == (("Resolved", "higher"), ("Latency", "lower"))
    assert args.max_parameters == 3_000_000_000


def test_benchmark_detail_parser_accepts_human_parameter_sizes():
    parser = build_parser()

    assert (
        parser.parse_args(
            ["benchmark", "--name", "LM", "--max-parameters", "500m"]
        ).max_parameters
        == 500_000_000
    )
    assert (
        parser.parse_args(
            ["benchmark", "--name", "LM", "--max-parameters", "1.5B"]
        ).max_parameters
        == 1_500_000_000
    )
    assert (
        parser.parse_args(
            ["benchmark", "--name", "LM", "--max-parameters", "3_000_000_000"]
        ).max_parameters
        == 3_000_000_000
    )

    for invalid in (
        "0",
        "-1",
        "1.5",
        "3K",
        "3B parameters",
        "_3B",
        "3_B",
        "3B_",
        "1__000",
        "1_.5B",
    ):
        errors = io.StringIO()
        with redirect_stderr(errors):
            try:
                parser.parse_args(
                    ["benchmark", "--name", "LM", "--max-parameters", invalid]
                )
            except SystemExit as error:
                assert error.code == 2
            else:
                raise AssertionError(f"accepted invalid parameter size: {invalid}")
        assert "--max-parameters" in errors.getvalue()


def test_benchmark_list_rejects_parent_parameter_filter(monkeypatch, capsys):
    class Client:
        def __init__(self):
            pass

        def get(self, _path, _params=None):
            return Response(b'{"count":0,"results":[]}', {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["benchmark", "--max-parameters", "3B", "list"]) == 2
    assert capsys.readouterr().err == (
        "pwc: --max-parameters is only valid with benchmark --name\n"
    )


def test_task_benchmark_list_uses_frontend_ranking_and_captured_tsv(monkeypatch):
    calls = []
    payload = {
        "task_id": "18",
        "task_slug": "ocr",
        "recent_days": 90,
        "results": [
            {
                "id": "2",
                "slug": "recent-ocr",
                "name": "Recent OCR",
                "description": "Recent OCR benchmark.",
                "hf_url": "https://huggingface.co/datasets/example/recent-ocr",
                "recent_paper_count": 4,
                "all_time_paper_count": 5,
                "trend_score": 1.3333,
                "support_weighted_score": 3.8627,
                "best_model_name": "Reader 2",
                "best_paper_title": "Recent OCR Paper",
                "best_code_url": "https://github.com/example/reader-2",
            },
            {
                "id": "1",
                "slug": "classic-ocr",
                "name": "Classic OCR",
                "description": None,
                "hf_url": None,
                "recent_paper_count": 1,
                "all_time_paper_count": 20,
                "trend_score": 0.3333,
                "support_weighted_score": 0.5941,
                "best_model_name": "Reader 1",
                "best_paper_title": "Classic OCR Paper",
                "best_code_url": None,
            },
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["benchmark", "list", "--task", "OCR"]) == 0

    assert calls[0][0] == "tasks/OCR/trending-benchmarks"
    assert calls[0][1]["min_recent_papers"] == 0
    rows = [row.split("\t") for row in output.getvalue().splitlines()]
    assert rows[0] == [
        "id",
        "slug",
        "name",
        "hf_url",
        "recent_papers",
        "ranking_score",
        "best_model",
        "paper_title",
        "code",
    ]
    assert "Recent OCR benchmark." not in output.getvalue()
    assert rows[1][:4] == [
        "2",
        "recent-ocr",
        "Recent OCR",
        "https://huggingface.co/datasets/example/recent-ocr",
    ]
    assert rows[2][2] == "Classic OCR"


def test_task_filter_takes_precedence_over_grouped_benchmark_display(
    monkeypatch, capsys
):
    payload = {
        "count": 1,
        "results": [
            {
                "id": "2",
                "slug": "recent-ocr",
                "name": "Recent OCR",
                "recent_paper_count": 4,
                "trend_score": 1.3333,
                "best_model_name": "Reader 2",
                "best_paper_title": "Recent OCR Paper",
            }
        ],
    }
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    assert main(["benchmark", "list", "--task", "OCR", "--group-by-area"]) == 0

    captured = capsys.readouterr()
    assert calls[0][0] == "tasks/OCR/trending-benchmarks"
    assert captured.out.startswith("id\tslug\tname\thf_url\t")
    assert captured.err == (
        "# filters select task-scoped flat output; --group-by-area ignored\n"
    )


def test_flat_benchmark_list_omits_descriptions_and_uses_captured_tsv(
    monkeypatch, capsys
):
    payload = {
        "count": 2,
        "results": [
            {
                "id": "2",
                "name": "Short",
                "description": "Short description.\n\nSecond paragraph.",
                "hf_url": None,
                "full_name": "S",
                "paper_count": 3,
            },
            {
                "id": "10",
                "name": "Longer Name",
                "description": "Longer benchmark description",
                "hf_url": "https://huggingface.co/datasets/example/longer",
                "full_name": "Full benchmark name",
                "paper_count": 12,
            },
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, _path, _params):
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    assert main(["benchmark", "list", "--flat"]) == 0

    output = capsys.readouterr().out
    assert "description" not in output
    assert output.splitlines() == [
        "id\tname\thf_url\tfull_name\tevals",
        "2\tShort\t\tS\t3",
        "10\tLonger Name\thttps://huggingface.co/datasets/example/longer"
        "\tFull benchmark name\t12",
    ]


@pytest.mark.parametrize(
    ("arguments", "ordering"),
    [
        ([], "name"),
        (["--order-dir", "desc"], "-name"),
        (["--order-by", "paper_count", "--order-dir", "desc"], "-paper_count"),
    ],
)
def test_flat_benchmark_list_orders_by_name_when_no_field_is_given(
    monkeypatch, arguments, ordering
):
    sent = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            sent.append((path, params))
            return Response(json.dumps({"count": 0, "results": []}).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    assert main(["benchmark", "list", "--search", "navigation", "--json", *arguments]) == 0

    assert sent[0][0] == "datasets/"
    assert sent[0][1]["ordering"] == ordering


def test_benchmark_list_groups_top_benchmarks_as_markdown(monkeypatch):
    calls = []
    payload = {
        "results": [
            {
                "id": "1",
                "name": "Vision",
                "tasks": [
                    {
                        "id": "10",
                        "name": "Image Classification",
                        "slug": "image-classification",
                        "paper_count": 100,
                        "benchmarks": [
                            {
                                "id": "20",
                                "name": "ImageNet [1K]",
                                "slug": "imagenet",
                                "full_name": "ImageNet Large Scale Visual Recognition",
                                "description": "Image classification benchmark.",
                                "hf_url": "https://huggingface.co/datasets/imagenet-1k",
                                "evaluation_count": 1234,
                                "featured_rank": 1,
                            }
                        ],
                    }
                ],
            }
        ]
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert (
            main(
                [
                    "benchmark",
                    "list",
                    "--group-by-area",
                    "--area",
                    "Vision",
                    "--benchmarks-per-task",
                    "5",
                ]
            )
            == 0
        )

    assert calls == [
        (
            "areas/with-task-benchmarks/",
            {"benchmarks_per_task": 5, "min_eval_count": 2},
        )
    ]
    assert output.getvalue() == (
        "# Area: Vision\n"
        "\n"
        "Inspect a benchmark with `pwc benchmark --name SLUG`.\n"
        "\n"
        "## Image Classification (`image-classification`)\n"
        "\n"
        "- ImageNet [1K] — description: Image classification benchmark.; HF: "
        "https://huggingface.co/datasets/imagenet-1k; full name: ImageNet Large Scale Visual Recognition; "
        "slug: `imagenet`; ID: `20`; 1,234 evaluations\n"
    )


def test_task_list_resolves_area_name_and_renders_compact_output(monkeypatch):
    calls = []
    areas = {
        "count": 2,
        "results": [{"id": "1", "name": "Vision"}, {"id": "6", "name": "Audio"}],
    }
    tasks = {
        "count": 1,
        "results": [
            {
                "id": "10",
                "slug": "image-classification",
                "name": "Image Classification",
                "area_id": "1",
                "level": 0,
                "paper_count": 123,
                "benchmark_count": 4,
                "evaluation_count": 567,
            }
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            payload = areas if path == "areas/" else tasks
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert (
            main(
                [
                    "task",
                    "list",
                    "--area",
                    "vision",
                    "--search",
                    "image",
                    "--page-size",
                    "1",
                    "--order-by",
                    "paper_count",
                    "--order-dir",
                    "desc",
                ]
            )
            == 0
        )

    assert calls == [
        ("areas/", {"page": 1, "page_size": 500, "ordering": "name"}),
        (
            "tasks/",
            {
                "page": 1,
                "page_size": 1,
                "q": "image",
                "area_id": "1",
                "level": None,
                "visible_only": False,
                "ordering": "-paper_count",
            },
        ),
    ]
    assert output.getvalue() == (
        "id\tslug\tname\tarea\tlevel\tpapers\tbenchmarks\tevals\n"
        "10\timage-classification\tImage Classification\tVision\t0\t123\t4\t567\n"
    )


def test_task_list_groups_complete_taxonomy_in_interactive_terminal(monkeypatch):
    payload = {
        "results": [
            {
                "id": "6",
                "name": "Audio",
                "tasks": [
                    {
                        "id": "259",
                        "slug": "audio-classification",
                        "name": "Audio Classification",
                        "paper_count": 63,
                        "benchmark_count": 1,
                        "evaluation_count": 8,
                    }
                ],
            },
            {
                "id": "1",
                "name": "Vision",
                "tasks": [
                    {
                        "id": "13",
                        "slug": "3d-generation",
                        "name": "3D generation",
                        "paper_count": 2389,
                        "benchmark_count": 12,
                        "evaluation_count": 345,
                    },
                    {
                        "id": "1",
                        "slug": "image-classification",
                        "name": "Image Classification",
                        "paper_count": 1,
                        "benchmark_count": 1,
                        "evaluation_count": 1,
                    },
                ],
            },
        ]
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            assert (path, params) == ("areas/with-tasks/", None)
            return Response(json.dumps(payload).encode(), {})

    class TerminalOutput(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = TerminalOutput()
    with redirect_stdout(output):
        assert main(["task", "list"]) == 0

    assert output.getvalue() == (
        "# Area: Audio\n"
        "- **Audio Classification** (`audio-classification`) — "
        "63 papers · 1 benchmark · 8 evals\n"
        "\n"
        "# Area: Vision\n"
        "- **3D generation** (`3d-generation`) — "
        "2,389 papers · 12 benchmarks · 345 evals\n"
        "- **Image Classification** (`image-classification`) — "
        "1 paper · 1 benchmark · 1 eval\n"
    )
    assert "(`13`)" not in output.getvalue()


def test_task_list_can_force_grouped_area_output_when_captured(monkeypatch):
    payload = {
        "results": [
            {"id": "6", "name": "Audio", "tasks": []},
            {
                "id": "1",
                "name": "Vision",
                "tasks": [
                    {
                        "id": "13",
                        "slug": "3d-generation",
                        "name": "3D generation",
                        "paper_count": 2389,
                        "benchmark_count": 12,
                        "evaluation_count": 345,
                    }
                ],
            },
        ]
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            assert (path, params) == ("areas/with-tasks/", None)
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["task", "list", "--group-by-area", "--area", "vision"]) == 0

    assert output.getvalue() == (
        "# Area: Vision\n- **3D generation** (`3d-generation`) — "
        "2,389 papers · 12 benchmarks · 345 evals\n"
    )


def test_task_detail_renders_task_page_sections(monkeypatch):
    calls = []
    search = {
        "count": 1,
        "results": [
            {
                "id": "17",
                "slug": "scene-text-recognition",
                "name": "Scene Text Recognition",
                "area_id": "1",
                "level": 1,
                "paper_count": 204,
                "benchmark_count": 21,
                "evaluation_count": 401,
            }
        ],
    }
    page = {
        "task": {
            "id": "17",
            "slug": "scene-text-recognition",
            "name": "Scene Text Recognition",
            "description": "Recognizing text in natural images.",
            "research_trends": ["Vision-language pretraining"],
            "area_id": "1",
            "level": 1,
            "paper_count": 204,
        },
        "parents": [{"id": "2", "slug": "ocr", "name": "OCR"}],
        "sisters": [{"id": "18", "slug": "text-detection", "name": "Text Detection"}],
        "recommended_frameworks": [
            {
                "id": "44",
                "url": "https://github.com/huggingface/transformers",
                "owner": "huggingface",
                "name": "transformers",
                "num_stars": 150000,
            }
        ],
        "children": [{"id": "19", "slug": "handwritten-text", "name": "Handwriting"}],
        "benchmarks": [
            {
                "id": "30",
                "slug": "iiit5k",
                "name": "IIIT5K",
                "paper_count": 12,
                "best_model_name": "Model A",
            },
            {
                "id": "32",
                "slug": "svt",
                "name": "SVT",
                "paper_count": 4,
                "best_model_name": "Model B",
            },
        ],
        "subtask_benchmarks": [
            {
                "subtask_id": "19",
                "benchmarks": [{"id": "31", "slug": "iam", "name": "IAM"}],
            }
        ],
    }
    papers = {
        "count": 204,
        "results": [
            {
                "id": "100",
                "arxiv_id": "2501.00001",
                "title": "A Better Text Recognizer",
                "published": "2025-01-01",
                "citation_count": 10,
                "methods": [{"id": "7", "slug": "transformer", "name": "Transformer"}],
            }
        ],
    }
    benchmark_trends = {
        "support_prior_papers": 2.0,
        "results": [
            {
                "id": "32",
                "slug": "svt",
                "name": "SVT",
                "support_weighted_score": 2.5,
            },
            {
                "id": "30",
                "slug": "iiit5k",
                "name": "IIIT5K",
                "support_weighted_score": 1.25,
            },
        ],
    }
    areas = {"count": 1, "results": [{"id": "1", "name": "Vision"}]}

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            payloads = {
                "tasks/": search,
                "tasks/17/page": page,
                "tasks/17/trending-benchmarks": benchmark_trends,
                "tasks/17/papers": papers,
                "areas/": areas,
            }
            return Response(json.dumps(payloads[path]).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["task", "--name", "scene-text-recognition"]) == 0

    rendered = output.getvalue()
    assert "# Scene Text Recognition" in rendered
    assert (
        "Area: Vision · Level: 1 · 204 papers · 21 benchmarks · 401 evaluations"
        in rendered
    )
    assert "## Recommended frameworks" in rendered
    assert (
        "[huggingface/transformers](https://github.com/huggingface/transformers)"
        in rendered
    )
    assert "## Sister tasks" in rendered
    assert "## Common methods (from 1 sampled papers)" in rendered
    assert "## Benchmarks by subtask" in rendered
    assert "## Trending papers (top 1 of 204)" in rendered
    assert rendered.index("SVT") < rendered.index("IIIT5K")
    assert "trend score: 2.50" in rendered
    assert calls == [
        ("tasks/", {"q": "scene-text-recognition", "page": 1, "page_size": 100}),
        ("tasks/17/page", None),
        (
            "tasks/17/trending-benchmarks",
            {"limit": 100, "min_recent_papers": 0},
        ),
        (
            "tasks/17/papers",
            {
                "page": 1,
                "page_size": 100,
                "order_by": "trending",
                "order_dir": "desc",
                "include_resources": True,
            },
        ),
        ("areas/", {"page": 1, "page_size": 500, "ordering": "name"}),
    ]


def test_task_detail_json_has_stable_composed_payload(monkeypatch, capsys):
    payloads = {
        "tasks/": {
            "count": 1,
            "results": [
                {
                    "id": "17",
                    "slug": "scene-text-recognition",
                    "name": "Scene Text Recognition",
                    "area_id": "1",
                }
            ],
        },
        "tasks/17/page": {
            "task": {"id": "17", "name": "Scene Text Recognition"},
            "recommended_frameworks": [],
            "benchmarks": [],
        },
        "tasks/17/trending-benchmarks": {"results": []},
        "tasks/17/papers": {"count": 0, "results": []},
        "tasks/17": {
            "id": "17",
            "slug": "scene-text-recognition",
            "name": "Scene Text Recognition",
            "area_id": "1",
        },
        "areas/": {"count": 1, "results": [{"id": "1", "name": "Vision"}]},
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            return Response(json.dumps(payloads[path]).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    assert main(["task", "--name", "Scene Text Recognition", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == "v1"
    assert result["data"]["task"]["id"] == "17"
    assert result["data"]["area"]["name"] == "Vision"
    assert result["data"]["paper_sample_size"] == 0

    assert main(["task", "--name", "17", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["task"]["id"] == "17"


def test_method_list_accepts_area_id_and_year_filter(monkeypatch):
    calls = []
    areas = {
        "count": 1,
        "results": [{"id": "6", "name": "Audio"}],
    }
    methods = {
        "count": 1,
        "results": [
            {
                "id": "20",
                "slug": "wav2vec-2",
                "name": "wav2vec 2.0",
                "full_name": "wav2vec 2.0",
                "area_id": "6",
                "introduced_year": 2020,
                "paper_count": 45,
            }
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            payload = areas if path == "areas/" else methods
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert (
            main(
                [
                    "method",
                    "list",
                    "--area",
                    "6",
                    "--search",
                    "wav2vec",
                    "--introduced-year",
                    "2020",
                ]
            )
            == 0
        )

    assert calls[1] == (
        "methods/",
        {
            "page": 1,
            "page_size": 50,
            "q": "wav2vec",
            "area_id": "6",
            "introduced_year": 2020,
            "ordering": "name",
        },
    )
    assert output.getvalue() == (
        "id\tslug\tname\tfull_name\tarea\tintroduced\tpapers\n"
        "20\twav2vec-2\twav2vec 2.0\twav2vec 2.0\tAudio\t2020\t45\n"
    )


def test_method_detail_resolves_exact_name_and_renders_source(monkeypatch):
    calls = []
    payloads = {
        "methods/": {
            "count": 1,
            "results": [
                {
                    "id": "2",
                    "slug": "transformer",
                    "name": "Transformer",
                    "full_name": "Transformer",
                }
            ],
        },
        "methods/2": {
            "id": "2",
            "slug": "transformer",
            "name": "Transformer",
            "description": "Attention-only architecture.",
            "area_id": "3",
            "introduced_year": 2017,
            "paper_count": 13086,
            "source_url": "/paper/1706.03762",
            "source_title": "Attention Is All You Need",
        },
        "areas/": {"count": 1, "results": [{"id": "3", "name": "General"}]},
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            return Response(json.dumps(payloads[path]).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["method", "--name", "Transformer"]) == 0

    rendered = output.getvalue()
    assert "# Transformer" in rendered
    assert "Area: General · Introduced: 2017 · 13,086 papers" in rendered
    assert (
        "[Attention Is All You Need](https://paperswithcode.co/paper/1706.03762)"
        in rendered
    )
    assert calls[0] == (
        "methods/",
        {"q": "Transformer", "page": 1, "page_size": 100},
    )

    calls.clear()
    with redirect_stdout(io.StringIO()):
        assert main(["method", "--name", "2"]) == 0
    assert calls == [
        ("methods/2", None),
        ("areas/", {"page": 1, "page_size": 500, "ordering": "name"}),
    ]


def _keyword_method_client(monkeypatch, catalog):
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            if path == "methods/" and params.get("q"):
                payload = {"count": 0, "results": []}
            elif path == "methods/":
                start = (params["page"] - 1) * params["page_size"]
                rows = catalog[start : start + params["page_size"]]
                payload = {"count": len(catalog), "results": rows}
            elif path == "areas/":
                payload = {"count": 0, "results": []}
            else:
                method_id = path.split("/")[1]
                payload = next(m for m in catalog if m["id"] == method_id)
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    return calls


def test_method_detail_resolves_keyword_alias(monkeypatch):
    catalog = [
        {
            "id": "1205",
            "slug": "gbdt",
            "name": "Gradient Boosted Decision Trees",
            "full_name": "Gradient Boosted Decision Trees (GBDT)",
            "keywords": "GBDT, GBDTs, GDBT, gradient boosting machine",
        },
        {
            "id": "9",
            "slug": "pi0",
            "name": "pi0",
            "full_name": "pi0",
            "keywords": "pi-0, pi zero",
        },
    ]
    calls = _keyword_method_client(monkeypatch, catalog)
    for alias, slug in (("gdbt", "gbdt"), ("GDBT", "gbdt"), ("pi 0", "pi0")):
        output = io.StringIO()
        with redirect_stdout(output):
            assert main(["method", "--name", alias, "--json"]) == 0
        assert json.loads(output.getvalue())["data"]["method"]["slug"] == slug
    assert ("methods/", {"page": 1, "page_size": 500}) in calls


def test_method_detail_keyword_alias_pages_past_first_page(monkeypatch):
    catalog = [
        {"id": str(i), "slug": f"m{i}", "name": f"Method {i}", "keywords": ""}
        for i in range(500)
    ] + [
        {
            "id": "vae",
            "slug": "vae",
            "name": "VAE",
            "keywords": "VAE, variational autoencoder",
        }
    ]
    calls = _keyword_method_client(monkeypatch, catalog)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["method", "--name", "Variational Autoencoder", "--json"]) == 0
    assert json.loads(output.getvalue())["data"]["method"]["slug"] == "vae"
    assert ("methods/", {"page": 2, "page_size": 500}) in calls


def test_method_detail_keyword_alias_must_be_unique(monkeypatch, capsys):
    catalog = [
        {"id": "1", "slug": "a", "name": "Alpha", "keywords": "shared, one"},
        {"id": "2", "slug": "b", "name": "Beta", "keywords": "Shared"},
    ]
    _keyword_method_client(monkeypatch, catalog)
    assert main(["method", "--name", "shared"]) != 0
    assert "Method not found: shared" in capsys.readouterr().err


def _resolved_method_slug(name):
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["method", "--name", name, "--json"]) == 0
    return json.loads(output.getvalue())["data"]["method"]["slug"]


def test_method_detail_resolves_trailing_acronym_and_alias(monkeypatch):
    catalog = [
        {
            "id": "1326",
            "slug": "iterative-closest-point",
            "name": "Iterative Closest Point",
            "full_name": "Iterative Closest Point (ICP)",
            "keywords": "iterative closest point",
        },
        {
            "id": "7",
            "slug": "zero",
            "name": "ZeRO",
            "full_name": "Zero Redundancy Optimizer",
            "keywords": "zero redundancy optimizer",
            "aliases": ["Fully Sharded Data Parallel (FSDP)"],
        },
        {
            "id": "8",
            "slug": "kaiming",
            "name": "Kaiming Initialization",
            "keywords": "kaiming initialization",
            "aliases": ["He Initialization"],
        },
    ]
    _keyword_method_client(monkeypatch, catalog)
    assert _resolved_method_slug("ICP") == "iterative-closest-point"
    assert _resolved_method_slug("icp") == "iterative-closest-point"
    assert _resolved_method_slug("FSDP") == "zero"
    assert _resolved_method_slug("Fully Sharded Data Parallel") == "zero"
    assert _resolved_method_slug("He Initialization") == "kaiming"


def test_method_detail_resolves_acronym_with_digits(monkeypatch, capsys):
    catalog = [
        {
            "id": "1",
            "slug": "actor-critic",
            "name": "Actor-Critic",
            "keywords": "actor-critic",
            "aliases": ["Advantage Actor-Critic (A2C)"],
        },
        {"id": "2", "slug": "w2v", "name": "Word Vectors (W2V)"},
        {"id": "3", "slug": "v2", "name": "Video Model (V2)"},
    ]
    _keyword_method_client(monkeypatch, catalog)
    assert _resolved_method_slug("A2C") == "actor-critic"
    assert _resolved_method_slug("Advantage Actor-Critic") == "actor-critic"
    assert _resolved_method_slug("w2v") == "w2v"
    assert main(["method", "--name", "V2"]) != 0
    assert "Method not found: V2" in capsys.readouterr().err


def test_method_detail_trailing_acronym_must_be_unique(monkeypatch, capsys):
    catalog = [
        {"id": "1", "slug": "a", "name": "Iterative Closest Point (ICP)"},
        {"id": "2", "slug": "b", "name": "In-Context Policy", "full_name": "In-Context Policy (ICP)"},
    ]
    _keyword_method_client(monkeypatch, catalog)
    assert main(["method", "--name", "ICP"]) != 0
    assert "Method not found: ICP" in capsys.readouterr().err


def test_method_detail_keyword_outranks_trailing_acronym(monkeypatch, capsys):
    catalog = [
        {"id": "1", "slug": "a", "name": "Alpha", "keywords": "ABC"},
        {"id": "2", "slug": "b", "name": "Another Big Car (ABC)"},
        {"id": "3", "slug": "c", "name": "Gamma", "keywords": "dup"},
        {"id": "4", "slug": "d", "name": "Delta", "keywords": "dup"},
        {"id": "5", "slug": "e", "name": "Durable Upper Pass (DUP)"},
    ]
    _keyword_method_client(monkeypatch, catalog)
    assert _resolved_method_slug("ABC") == "a"
    assert main(["method", "--name", "dup"]) != 0
    assert "Method not found: dup" in capsys.readouterr().err


def test_method_detail_ignores_parenthetical_that_is_not_an_acronym(
    monkeypatch, capsys
):
    catalog = [{"id": "1", "slug": "a", "name": "Swin Transformer (Video)"}]
    _keyword_method_client(monkeypatch, catalog)
    assert main(["method", "--name", "Video"]) != 0
    assert "Method not found: Video" in capsys.readouterr().err


def _keyword_task_client(monkeypatch, catalog):
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            if path == "tasks/" and params.get("q"):
                payload = {"count": 0, "results": []}
            elif path == "tasks/":
                start = (params["page"] - 1) * params["page_size"]
                payload = {
                    "count": len(catalog),
                    "results": catalog[start : start + params["page_size"]],
                }
            elif path == "areas/":
                payload = {"count": 0, "results": []}
            elif path.endswith("/page"):
                task_id = path.split("/")[1]
                task = next(t for t in catalog if t["id"] == task_id)
                payload = {"task": task, "benchmarks": [], "subtask_benchmarks": []}
            elif path.endswith("/trending-benchmarks"):
                payload = {"results": []}
            else:
                payload = {"count": 0, "results": []}
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    return calls


def _task_catalog_rows(count):
    return [
        {"id": str(i), "slug": f"task-{i}", "name": f"Task {i}", "level": 0}
        for i in range(count)
    ]


def test_task_detail_resolves_keyword_synonym_across_pages(monkeypatch):
    catalog = _task_catalog_rows(150) + [
        {
            "id": "900",
            "slug": "visual-speech-recognition",
            "name": "Visual Speech Recognition",
            "level": 1,
            "keywords": "visual speech recognition, lip reading, lip-reading, AVSR",
        }
    ]
    calls = _keyword_task_client(monkeypatch, catalog)
    for alias in ("lip reading", "Lip-Reading", "avsr"):
        output = io.StringIO()
        with redirect_stdout(output):
            assert main(["task", "--name", alias, "--json"]) == 0
        task = json.loads(output.getvalue())["data"]["task"]
        assert task["slug"] == "visual-speech-recognition"
    assert ("tasks/", {"page": 2, "page_size": 100}) in calls


def test_task_detail_keyword_prefers_the_only_deepest_match(monkeypatch):
    catalog = [
        {
            "id": "1",
            "slug": "image-restoration",
            "name": "Image Restoration",
            "level": 0,
            "keywords": "image restoration, dehazing",
        },
        {
            "id": "2",
            "slug": "image-dehazing",
            "name": "Image Dehazing",
            "level": 1,
            "keywords": "image dehazing, dehazing",
        },
    ]
    _keyword_task_client(monkeypatch, catalog)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["task", "--name", "dehazing", "--json"]) == 0
    assert json.loads(output.getvalue())["data"]["task"]["slug"] == "image-dehazing"


def test_task_detail_keyword_shared_at_one_level_stays_unresolved(
    monkeypatch, capsys
):
    catalog = [
        {"id": "1", "slug": "a", "name": "Alpha", "level": 0, "keywords": "shared"},
        {"id": "2", "slug": "b", "name": "Beta", "level": 0, "keywords": "Shared"},
    ]
    _keyword_task_client(monkeypatch, catalog)
    assert main(["task", "--name", "shared"]) != 0
    assert "Task not found: shared" in capsys.readouterr().err


def test_conference_list_filters_complete_response_by_year(monkeypatch):
    payload = {
        "count": 2,
        "results": [
            {
                "slug": "cvpr-2025",
                "name": "CVPR 2025",
                "year": 2025,
                "paper_count": 1834,
                "location": "Nashville, USA",
            },
            {
                "slug": "cvpr-2026",
                "name": "CVPR 2026",
                "year": 2026,
                "paper_count": 2200,
                "location": "Denver, USA",
            },
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            assert (path, params) == ("conferences/", None)
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["conference", "list", "--year", "2025"]) == 0

    assert output.getvalue() == (
        "slug\tname\tyear\tpapers\tlocation\n"
        "cvpr-2025\tCVPR 2025\t2025\t1834\tNashville, USA\n"
    )


def test_conference_detail_accepts_name_slug_or_id(monkeypatch, capsys):
    listing = {
        "count": 1,
        "results": [
            {"id": "7", "slug": "cvpr-2026", "name": "CVPR 2026", "year": 2026}
        ],
    }
    detail = {
        "id": "7",
        "slug": "cvpr-2026",
        "name": "CVPR 2026",
        "year": 2026,
        "paper_count": 2677,
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            payload = listing if path == "conferences/" else detail
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    for reference in ("CVPR 2026", "cvpr-2026", "7"):
        assert main(["conference", "--name", reference, "--json"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["data"]["slug"] == "cvpr-2026"


def test_conference_list_aligns_columns_in_interactive_terminal(monkeypatch):
    payload = {
        "count": 2,
        "results": [
            {
                "slug": "cvpr-2025",
                "name": "CVPR 2025",
                "year": 2025,
                "paper_count": 1834,
                "location": "Nashville, USA",
            },
            {
                "slug": "neurips-2025",
                "name": "NeurIPS 2025",
                "year": 2025,
                "paper_count": 2763,
                "location": "San Diego, USA",
            },
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            assert (path, params) == ("conferences/", None)
            return Response(json.dumps(payload).encode(), {})

    class TerminalOutput(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = TerminalOutput()
    with redirect_stdout(output):
        assert main(["conference", "list"]) == 0

    assert output.getvalue() == (
        "slug          name          year  papers  location\n"
        "cvpr-2025     CVPR 2025     2025    1834  Nashville, USA\n"
        "neurips-2025  NeurIPS 2025  2025    2763  San Diego, USA\n"
    )


def test_organization_detail_and_featured_list(monkeypatch, capsys):
    listing = {
        "count": 1,
        "results": [
            {
                "id": "1",
                "slug": "nvidia",
                "name": "NVIDIA",
                "paper_count": 158,
                "is_featured": True,
                "trending_rank": 1,
            }
        ],
    }
    detail = {
        **listing["results"][0],
        "hf_url": "https://huggingface.co/nvidia",
        "website_url": "https://www.nvidia.com/",
    }
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            payload = detail if path == "organizations/nvidia" else listing
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    assert main(["organization", "--name", "NVIDIA", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["slug"] == "nvidia"

    assert main(["organization", "list", "--featured-only"]) == 0
    assert "1\tnvidia\tNVIDIA\t158\tyes\t1" in capsys.readouterr().out
    assert calls == [
        ("organizations/", {"featured_only": False}),
        ("organizations/nvidia", None),
        ("organizations/", {"featured_only": True}),
    ]


def test_framework_detail_and_filtered_list_flatten_catalog(monkeypatch, capsys):
    catalog = {
        "domains": [
            {
                "slug": "llm",
                "name": "Large Language Models",
                "categories": [
                    {
                        "slug": "inference",
                        "name": "Inference & Serving",
                        "frameworks": [
                            {
                                "id": "11",
                                "slug": "vllm",
                                "name": "vLLM",
                                "description": "High-throughput serving.",
                                "platforms": ["gpu"],
                                "paper_count": 73,
                            },
                            {
                                "id": "9",
                                "slug": "llama-cpp",
                                "name": "llama.cpp",
                                "description": "Portable inference.",
                                "platforms": ["cpu", "apple"],
                                "paper_count": 2,
                            },
                        ],
                    }
                ],
            }
        ]
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            assert (path, params) == ("frameworks/", None)
            return Response(json.dumps(catalog).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    assert main(["framework", "--name", "11", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["slug"] == "vllm"
    assert result["data"]["domain_slug"] == "llm"

    assert main(["framework", "list", "--platform", "apple"]) == 0
    output = capsys.readouterr().out
    assert "llama-cpp" in output
    assert "vllm" not in output


def test_unknown_area_lists_valid_choices(monkeypatch):
    areas = {
        "count": 2,
        "results": [{"id": "1", "name": "Vision"}, {"id": "6", "name": "Audio"}],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            assert path == "areas/"
            return Response(json.dumps(areas).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    errors = io.StringIO()
    with redirect_stderr(errors):
        assert main(["task", "list", "--area", "Robotics"]) == 5
    assert errors.getvalue() == (
        "pwc: Area not found: Robotics; available areas: Audio, Vision\n"
    )


def test_benchmark_detail_renders_merged_markdown_leaderboard(monkeypatch):
    calls = []
    benchmark_payload = {
        "count": 1,
        "results": [
            {
                "id": "42",
                "name": "SWE-Bench Pro",
                "slug": "swe-bench-pro",
                "description": "A coding-agent benchmark.",
            }
        ],
    }
    evaluations_payload = {
        "count": 3,
        "results": [
            {
                "id": "1",
                "paper_id": "9",
                "task_id": "3",
                "dataset_id": "42",
                "model_name": "Agent | One",
                "metrics": {"Resolved": 55.5},
                "best_metric": "Resolved",
                "best_rank": 1,
                "num_parameters": 10_000_000_000,
                "paper_title": "An Agent Paper",
                "paper_arxiv_id": "2601.12345",
                "paper_published_date": "2026-01-20",
                "task_name": "Coding Agents",
                "is_open": False,
            },
            {
                "id": "2",
                "paper_id": "9",
                "task_id": "3",
                "dataset_id": "42",
                "model_name": "Agent | One",
                "metrics": {"Pass@1": 50},
                "best_metric": "Pass@1",
                "best_rank": 2,
                "num_parameters": 10_000_000_000,
                "paper_title": "An Agent Paper",
                "paper_arxiv_id": "2601.12345",
                "paper_published_date": "2026-01-20",
                "task_name": "Coding Agents",
                "is_open": False,
            },
            {
                "id": "3",
                "paper_id": "9",
                "task_id": "8",
                "dataset_id": "42",
                "model_name": "Agent | One",
                "metrics": {"Resolved": 55.5},
                "best_metric": "Resolved",
                "best_rank": 4,
                "num_parameters": 10_000_000_000,
                "paper_title": "An Agent Paper",
                "paper_arxiv_id": "2601.12345",
                "paper_published_date": "2026-01-20",
                "task_name": "Software Engineering",
                "task_slug": "software-engineering",
                "is_open": False,
            },
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            payload = benchmark_payload if path == "datasets/" else evaluations_payload
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["benchmark", "--name", "SWE-Bench Pro"]) == 0

    rendered = output.getvalue()
    assert "# SWE-Bench Pro" in rendered
    assert "Agent \\| One" in rendered
    assert "| 1 | Agent \\| One | 10B |" in rendered
    assert "Resolved: 55.5, Pass@1: 50" in rendered
    assert "[An Agent Paper](https://paperswithcode.co/paper/2601.12345)" in rendered
    assert "2026-01-20" in rendered
    assert calls[1] == (
        "datasets/42/evaluations/",
        {
            "page": 1,
            "page_size": 20,
            "ordering": "best_rank",
            "is_open": None,
        },
    )
    json_output = io.StringIO()
    with redirect_stdout(json_output):
        assert main(["benchmark", "--name", "SWE-Bench Pro", "--json"]) == 0
    rows = json.loads(json_output.getvalue())["data"]["results"]
    assert len(rows) == 1
    assert rows[0]["rank_scopes"] == [
        {
            "task_id": "3",
            "task_name": "Coding Agents",
            "task_slug": None,
            "rank": 1,
        },
        {
            "task_id": "8",
            "task_name": "Software Engineering",
            "task_slug": "software-engineering",
            "rank": 4,
        },
    ]


def test_benchmark_detail_resolves_a_numeric_id_the_name_search_misses(monkeypatch):
    from pwc_cli.transport import HTTPStatusError

    calls = []
    details = {
        "datasets/2737": {
            "id": "2737",
            "name": "ETH3D (relative, log-aligned)",
            "slug": "eth3d-relative-log-aligned",
        }
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append(path)
            if path == "datasets/" or path.endswith("/evaluations/"):
                payload = {"count": 0, "results": []}
            elif path in details:
                payload = details[path]
            else:
                raise HTTPStatusError(404, "Not Found")
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["benchmark", "--name", "2737"]) == 0
    assert "# ETH3D (relative, log-aligned)" in output.getvalue()
    assert calls[:3] == [
        "datasets/",
        "datasets/2737",
        "datasets/2737/evaluations/",
    ]

    assert main(["benchmark", "--name", "404404"]) != 0
    calls.clear()
    assert main(["benchmark", "--name", "Missing Bench"]) != 0
    assert calls == ["datasets/"]


def test_benchmark_detail_renders_aligned_table_in_terminal(monkeypatch):
    benchmark_payload = {
        "count": 1,
        "results": [
            {
                "id": "42",
                "name": "SWE-Bench Pro",
                "slug": "swe-bench-pro",
                "description": "A coding-agent benchmark.",
            }
        ],
    }
    evaluations_payload = {
        "count": 1,
        "results": [
            {
                "id": "1",
                "paper_id": "9",
                "task_id": "3",
                "dataset_id": "42",
                "model_name": "Agent One",
                "metrics": {"Resolved": 55.5},
                "best_metric": "Resolved",
                "best_rank": 1,
                "paper_title": "An Agent Paper",
                "paper_arxiv_id": "2601.12345",
                "paper_published_date": "2026-01-20",
                "task_name": "Coding Agents",
                "is_open": False,
            }
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            payload = benchmark_payload if path == "datasets/" else evaluations_payload
            return Response(json.dumps(payload).encode(), {})

    class TerminalBuffer(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = TerminalBuffer()
    with redirect_stdout(output):
        assert main(["benchmark", "--name", "SWE-Bench Pro"]) == 0

    rendered = output.getvalue()
    assert rendered.startswith("SWE-Bench Pro\n\nA coding-agent benchmark.\n")
    assert (
        "View benchmark: https://paperswithcode.co/benchmark/swe-bench-pro" in rendered
    )
    assert "Rank  Model      Parameters  Scores          Task" in rendered
    assert "   1  Agent One  —           Resolved: 55.5  Coding Agents" in rendered
    assert "An Agent Paper [2601.12345]" in rendered
    assert "| ---:" not in rendered


def _parameter_filter_client(monkeypatch, evaluations_payload):
    benchmark_payload = {
        "count": 1,
        "results": [{"id": "42", "name": "Language Model Benchmark", "slug": "lmb"}],
    }
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            payload = benchmark_payload if path == "datasets/" else evaluations_payload
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    return calls


def test_benchmark_detail_filters_by_inclusive_max_parameters(monkeypatch, capsys):
    evaluations_payload = {
        "count": 1,
        "next_page": None,
        "previous_page": None,
        "parameter_coverage_known": 1,
        "parameter_coverage_total": 2,
        "results": [
            {
                "id": "1",
                "paper_id": "9",
                "task_id": "3",
                "dataset_id": "42",
                "model_name": "Edge 3B",
                "metrics": {"Perplexity": 12.5},
                "best_metric": "Perplexity",
                "best_rank": 4,
                "num_parameters": 3_000_000_000,
                "is_open": True,
            }
        ],
    }
    calls = _parameter_filter_client(monkeypatch, evaluations_payload)

    assert (
        main(
            [
                "benchmark",
                "--name",
                "Language Model Benchmark",
                "--is-open",
                "true",
                "--max-parameters",
                "3B",
                "--json",
            ]
        )
        == 0
    )

    assert calls[1] == (
        "evaluations/",
        {
            "page": 1,
            "page_size": 20,
            "dataset_id": "42",
            "ordering": "best_rank",
            "is_open": "true",
            "max_parameters_exclusive": 3_000_000_001,
        },
    )
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["matched_count"] == 1
    assert result["data"]["results"][0]["model_name"] == "Edge 3B"
    assert result["data"]["results"][0]["num_parameters"] == 3_000_000_000

    assert (
        main(
            [
                "benchmark",
                "--name",
                "Language Model Benchmark",
                "--max-parameters",
                "3B",
            ]
        )
        == 0
    )
    rendered = capsys.readouterr().out
    assert "| Rank | Model | Parameters | Scores |" in rendered
    assert "| 4 | Edge 3B | 3B | Perplexity: 12.5 |" in rendered


def test_benchmark_detail_parameter_filter_fails_closed_without_api_support(
    monkeypatch, capsys
):
    unsupported_payload = {"count": 0, "results": []}
    _parameter_filter_client(monkeypatch, unsupported_payload)

    assert (
        main(
            [
                "benchmark",
                "--name",
                "Language Model Benchmark",
                "--max-parameters",
                "3B",
            ]
        )
        == 4
    )
    assert capsys.readouterr().err == (
        "pwc: parameter filtering requires a compatible API; server must be upgraded\n"
    )


def test_benchmark_detail_parameter_filter_rejects_out_of_bound_response(
    monkeypatch, capsys
):
    invalid_payload = {
        "count": 1,
        "parameter_coverage_known": 1,
        "parameter_coverage_total": 1,
        "results": [
            {
                "paper_id": "9",
                "task_id": "3",
                "dataset_id": "42",
                "model_name": "Too Large",
                "metrics": {"Perplexity": 10},
                "num_parameters": 3_000_000_001,
            }
        ],
    }

    _parameter_filter_client(monkeypatch, invalid_payload)

    assert (
        main(
            [
                "benchmark",
                "--name",
                "Language Model Benchmark",
                "--max-parameters",
                "3B",
            ]
        )
        == 4
    )
    assert capsys.readouterr().err == (
        "pwc: API returned a model outside the requested parameter limit\n"
    )


def test_benchmark_detail_parameter_filter_rejects_conflicting_sibling_counts(
    monkeypatch, capsys
):
    invalid_payload = {
        "count": 1,
        "parameter_coverage_known": 1,
        "parameter_coverage_total": 1,
        "results": [
            {
                "paper_id": "9",
                "task_id": "3",
                "dataset_id": "42",
                "model_name": "Conflicting",
                "metrics": {"Perplexity": 10},
                "num_parameters": 2_000_000_000,
            },
            {
                "paper_id": "9",
                "task_id": "3",
                "dataset_id": "42",
                "model_name": "Conflicting",
                "metrics": {"Accuracy": 90},
                "num_parameters": 2_500_000_000,
            },
        ],
    }

    _parameter_filter_client(monkeypatch, invalid_payload)

    assert (
        main(
            [
                "benchmark",
                "--name",
                "Language Model Benchmark",
                "--max-parameters",
                "3B",
            ]
        )
        == 4
    )
    assert capsys.readouterr().err == (
        "pwc: API returned a model outside the requested parameter limit\n"
    )


def test_benchmark_detail_parameter_filter_rejects_incomplete_sibling_counts(
    monkeypatch, capsys
):
    invalid_payload = {
        "count": 1,
        "parameter_coverage_known": 1,
        "parameter_coverage_total": 1,
        "results": [
            {
                "paper_id": "9",
                "task_id": "3",
                "dataset_id": "42",
                "model_name": "Incomplete",
                "metrics": {"Perplexity": 10},
                "num_parameters": 2_000_000_000,
            },
            {
                "paper_id": "9",
                "task_id": "3",
                "dataset_id": "42",
                "model_name": "Incomplete",
                "metrics": {"Accuracy": 90},
                "num_parameters": None,
            },
        ],
    }
    _parameter_filter_client(monkeypatch, invalid_payload)

    assert (
        main(
            [
                "benchmark",
                "--name",
                "Language Model Benchmark",
                "--max-parameters",
                "3B",
            ]
        )
        == 4
    )
    assert capsys.readouterr().err == (
        "pwc: API returned a model outside the requested parameter limit\n"
    )


def test_benchmark_detail_parameter_filter_composes_with_metric_pagination(
    monkeypatch, capsys
):
    benchmark_payload = {
        "count": 1,
        "results": [{"id": "42", "name": "Language Model Benchmark"}],
    }
    pages = {
        1: {
            "count": 2,
            "next_page": 2,
            "parameter_coverage_known": 2,
            "parameter_coverage_total": 3,
            "results": [
                {
                    "paper_id": "1",
                    "task_id": "3",
                    "dataset_id": "42",
                    "model_name": "Model A",
                    "metrics": {"Accuracy": 80},
                    "num_parameters": 1_000_000_000,
                },
                {
                    "paper_id": "1",
                    "task_id": "3",
                    "dataset_id": "42",
                    "model_name": "Model A",
                    "metrics": {"Latency": 5},
                    "num_parameters": 1_000_000_000,
                },
            ],
        },
        2: {
            "count": 2,
            "next_page": None,
            "parameter_coverage_known": 2,
            "parameter_coverage_total": 3,
            "results": [
                {
                    "paper_id": "2",
                    "task_id": "3",
                    "dataset_id": "42",
                    "model_name": "Model B",
                    "metrics": {"Accuracy": 90, "Latency": 7},
                    "num_parameters": 2_000_000_000,
                }
            ],
        },
    }
    evaluation_calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            if path == "datasets/":
                return Response(json.dumps(benchmark_payload).encode(), {})
            evaluation_calls.append(params)
            return Response(json.dumps(pages[params["page"]]).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert (
        main(
            [
                "benchmark",
                "--name",
                "Language Model Benchmark",
                "--max-parameters",
                "2B",
                "--require-metrics",
                "Accuracy,Latency",
                "--sort",
                "Accuracy:desc",
                "--json",
            ]
        )
        == 0
    )

    result = json.loads(capsys.readouterr().out)
    assert [row["model_name"] for row in result["data"]["results"]] == [
        "Model B",
        "Model A",
    ]
    assert [call["page"] for call in evaluation_calls] == [1, 2]


def test_benchmark_detail_filters_sorts_and_computes_pareto_frontier(
    monkeypatch, capsys
):
    benchmark_payload = {
        "count": 1,
        "results": [{"id": "6", "name": "COCO", "slug": "coco"}],
    }
    evaluation_pages = {
        1: {
            "count": 3,
            "results": [
                {
                    "id": "1",
                    "paper_id": "1",
                    "task_id": "3",
                    "dataset_id": "6",
                    "model_name": "Accurate",
                    "metrics": {"mAP": 60, "FPS": 30},
                    "best_rank": 1,
                },
                {
                    "id": "2",
                    "paper_id": "2",
                    "task_id": "3",
                    "dataset_id": "6",
                    "model_name": "Fast",
                    "metrics": {"mAP": "58", "FPS": "100"},
                    "best_rank": 2,
                },
            ],
        },
        2: {
            "count": 3,
            "results": [
                {
                    "id": "3",
                    "paper_id": "3",
                    "task_id": "3",
                    "dataset_id": "6",
                    "model_name": "Dominated",
                    "metrics": {"mAP": 57, "FPS": 50},
                    "best_rank": 3,
                }
            ],
        },
    }
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            if path == "datasets/":
                return Response(json.dumps(benchmark_payload).encode(), {})
            return Response(json.dumps(evaluation_pages[params["page"]]).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    assert (
        main(
            [
                "benchmark",
                "--name",
                "COCO",
                "--pareto",
                "mAP:higher,FPS:higher",
                "--sort",
                "FPS:desc",
            ]
        )
        == 0
    )

    captured = capsys.readouterr()
    assert captured.err == ""
    assert (
        "Showing 2 of 2 matching results."
        in captured.out
    )
    assert captured.out.index("Fast") < captured.out.index("Accurate")
    assert "Dominated" not in captured.out
    assert [params["page"] for path, params in calls if path != "datasets/"] == [1, 2]


def test_benchmark_detail_metric_thresholds_and_unknown_metric(monkeypatch, capsys):
    benchmark_payload = {
        "count": 1,
        "results": [{"id": "6", "name": "COCO", "slug": "coco"}],
    }
    evaluations_payload = {
        "count": 2,
        "results": [
            {
                "paper_id": "1",
                "task_id": "3",
                "dataset_id": "6",
                "model_name": "Fast",
                "metrics": {"mAP": 58, "FPS": 100},
            },
            {
                "paper_id": "2",
                "task_id": "3",
                "dataset_id": "6",
                "model_name": "Slow",
                "metrics": {"mAP": 62, "FPS": 20},
            },
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, _params):
            payload = benchmark_payload if path == "datasets/" else evaluations_payload
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    assert (
        main(
            [
                "benchmark",
                "--name",
                "COCO",
                "--require-metrics",
                "mAP,FPS",
                "--min",
                "FPS=60",
                "--max",
                "mAP=60",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "Fast" in captured.out
    assert "Slow" not in captured.out

    assert main(["benchmark", "--name", "COCO", "--sort", "Latency"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "unknown metric(s): latency; available metrics: FPS, mAP" in captured.err


def test_top_level_version_is_offline_and_stable():
    output = io.StringIO()
    with redirect_stdout(output):
        try:
            build_parser().parse_args(["--version"])
        except SystemExit as error:
            assert error.code == 0
    assert output.getvalue() == "pwc 0.5.3\tapi v1\n"


def test_search_default_output_is_compact_deterministic_tsv(monkeypatch):
    payload = {
        "count": 1,
        "results": [
            {
                "arxiv_id": "2501.01234",
                "title": "Line one\nline two",
                "published": "2025-01-03",
                "citation_count": 42,
                "has_official_implementation": True,
                "code_repository_count": 3,
            }
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, _path, _params):
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["search", "vision"]) == 0
    assert output.getvalue() == (
        "id\ttitle\tyear\tcitations\n2501.01234\tLine one\\nline two\t2025\t42\n"
    )

    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["search", "vision", "--implementation-coverage"]) == 0
    assert output.getvalue() == (
        "id\ttitle\tyear\tcitations\tofficial_implementation\tcode_repositories\n"
        "2501.01234\tLine one\\nline two\t2025\t42\ttrue\t3\n"
    )


def test_search_official_implementation_filter_is_forwarded_and_fail_closed(
    monkeypatch, capsys
):
    calls = []
    payloads = [
        {"results": [], "applied_filters": {}},
        {
            "results": [],
            "applied_filters": {"has_official_implementation": "true"},
        },
    ]

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            return Response(json.dumps(payloads.pop(0)).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    command = ["search", "vision", "--has-official-implementation"]

    assert main(command) == 4
    assert "did not confirm has_official_implementation" in capsys.readouterr().err
    assert main(command) == 0
    capsys.readouterr()

    assert calls[0][0] == "papers/search"
    assert calls[0][1]["has_official_implementation"] is True


def test_paper_list_forwards_confirmed_official_implementation_filter(monkeypatch):
    calls = []
    payload = {
        "results": [],
        "applied_filters": {"has_official_implementation": "true"},
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    assert main(["paper", "list", "--has-official-implementation"]) == 0

    assert calls[0][0] == "papers/"
    assert calls[0][1]["has_official_implementation"] is True


def test_all_paper_commands_resolve_exact_titles(monkeypatch):
    title = "Transformers Are RNNs"
    resolved = "2006.16236"
    search_payload = {
        "count": 1,
        "results": [{"arxiv_id": resolved, "title": title}],
    }
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            if path == "papers/search":
                return Response(json.dumps(search_payload).encode(), {})
            if path == f"papers/{resolved}":
                return Response(
                    json.dumps({"arxiv_id": resolved, "title": title}).encode(), {}
                )
            if path == f"research/papers/{resolved}/read":
                return Response(b"# Paper", {})
            if path == f"papers/{resolved}/related":
                return Response(b'{"count":0,"results":[]}', {})
            if path == f"research/papers/{resolved}/lineage":
                return Response(
                    json.dumps(
                        {
                            "paper": {"reference": resolved, "title": title},
                            "predecessors": [],
                            "successors": [],
                        }
                    ).encode(),
                    {},
                )
            raise AssertionError(path)

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    commands = (
        (
            ["paper", "info", title.lower()],
            (f"papers/{resolved}", {"include_resources": False}),
        ),
        (
            ["paper", "read", title.lower()],
            (f"research/papers/{resolved}/read", None),
        ),
        (
            ["paper", "related", title.lower()],
            (f"papers/{resolved}/related", {"limit": 4}),
        ),
        (
            ["paper", "lineage", "list", title.lower()],
            (f"research/papers/{resolved}/lineage", None),
        ),
    )

    for argv, expected_request in commands:
        calls.clear()
        with redirect_stdout(io.StringIO()):
            assert main(argv) == 0
        assert calls == [
            (
                "papers/search",
                {
                    "q": title.lower(),
                    "page": 1,
                    "page_size": 20,
                    "mode": "keyword",
                },
            ),
            expected_request,
        ]


def test_ambiguous_paper_title_is_rejected_with_matches(monkeypatch):
    title = "A Shared Title"
    payload = {
        "count": 2,
        "results": [
            {"arxiv_id": "2501.00001", "title": title},
            {"arxiv_id": "2501.00002", "title": title},
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            assert path == "papers/search"
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    errors = io.StringIO()
    with redirect_stderr(errors):
        assert main(["paper", "info", title]) == 5
    assert errors.getvalue() == (
        "pwc: Paper title is ambiguous: A Shared Title; "
        "A Shared Title (2501.00001); A Shared Title (2501.00002)\n"
    )


def test_paper_info_renders_metadata_and_abstract_sections(monkeypatch):
    payload = {
        "arxiv_id": "2501.01234",
        "title": "A Paper",
        "abstract": "First line.\nSecond line.",
        "published": "2025-01-03",
        "authors": ["Ada Researcher", "Grace Scientist"],
        "organizations": [{"id": "1", "name": "Example AI", "slug": "example"}],
        "citation_count": 42,
        "has_official_implementation": False,
        "code_repository_count": 2,
        "url_abs": "https://paperswithcode.co/paper/2501.01234",
    }

    class Client:
        def __init__(self):
            pass

        def get(self, _path, _params):
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["paper", "info", "2501.01234"]) == 0

    assert output.getvalue() == (
        "id: 2501.01234\n"
        "title: A Paper\n"
        "published: 2025-01-03\n"
        "authors: Ada Researcher, Grace Scientist\n"
        "organizations: Example AI\n"
        "citations: 42\n"
        "official_implementation: false\n"
        "code_repositories: 2\n"
        "url: https://paperswithcode.co/paper/2501.01234\n"
        "\n"
        "## Abstract\n"
        "\n"
        "First line.\n"
        "Second line.\n"
        "\n"
        "## Paper lineage\n"
        "\n"
        "### Predecessors\n"
        "\n"
        "- No explicit catalog links (this does not mean none exist)\n"
        "\n"
        "### Successors\n"
        "\n"
        "- No explicit catalog links (this does not mean none exist)\n"
    )


def test_paper_info_renders_linked_lineage_sections(monkeypatch):
    payload = {
        "arxiv_id": "2501.01234",
        "title": "A Paper",
        "predecessor_papers": [
            {
                "title": "Earlier [Paper]",
                "route_identifier": "2401.00001",
                "published": "2024-01-02",
            }
        ],
        "successor_papers": [
            {
                "title": "Later Paper",
                "route_identifier": "2601.00001",
                "published": None,
            }
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, _path, _params):
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["paper", "info", "2501.01234"]) == 0

    assert output.getvalue().endswith(
        "\n## Paper lineage\n\n"
        "### Predecessors\n\n"
        "- [Earlier \\[Paper\\]](https://paperswithcode.co/paper/2401.00001)"
        " (2024-01-02)\n\n"
        "### Successors\n\n"
        "- [Later Paper](https://paperswithcode.co/paper/2601.00001)\n"
    )


def test_paper_info_renders_linked_resources_when_requested(monkeypatch):
    calls = []
    payload = {
        "arxiv_id": "2501.01234",
        "title": "A Paper",
        "has_official_implementation": True,
        "code_repository_count": 2,
        "repositories": [
            {"url": "https://github.com/example/implementation", "is_official": False},
            {"url": "https://github.com/example/official", "is_official": True},
        ],
        "project_pages": [
            {"url": "https://example.org/community", "is_official": False},
            {"url": "https://example.org/project", "is_official": True},
        ],
        "hf_models": ["https://huggingface.co/example/model"],
        "hf_datasets": ["https://huggingface.co/datasets/example/data"],
        "hf_spaces": ["https://huggingface.co/spaces/example/demo"],
        "x_threads": [
            {
                "url": "https://x.com/author/status/123",
                "author_name": "Ada Author",
                "author_handle": "author",
            }
        ],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["paper", "info", "2501.01234", "--include-resources"]) == 0

    assert calls == [
        ("papers/2501.01234", {"include_resources": True}),
    ]
    assert output.getvalue() == (
        "id: 2501.01234\n"
        "title: A Paper\n"
        "official_implementation: true\n"
        "code_repositories: 2\n"
        "\n"
        "## Paper lineage\n"
        "\n"
        "### Predecessors\n"
        "\n"
        "- No explicit catalog links (this does not mean none exist)\n"
        "\n"
        "### Successors\n"
        "\n"
        "- No explicit catalog links (this does not mean none exist)\n"
        "\n"
        "## Repositories\n"
        "\n"
        "- **Official:** https://github.com/example/official\n"
        "- https://github.com/example/implementation\n"
        "\n"
        "## Project pages\n"
        "\n"
        "- **Official:** https://example.org/project\n"
        "- https://example.org/community\n"
        "\n"
        "## Hugging Face artifacts\n"
        "\n"
        "- **Model:** https://huggingface.co/example/model\n"
        "- **Dataset:** https://huggingface.co/datasets/example/data\n"
        "- **Space:** https://huggingface.co/spaces/example/demo\n"
        "\n"
        "## X threads\n"
        "\n"
        "- **Ada Author (@author):** https://x.com/author/status/123\n"
    )


def test_paper_info_include_evals_renders_paginated_markdown_table(monkeypatch):
    calls = []
    paper_payload = {
        "id": "9",
        "arxiv_id": "2607.24653",
        "title": "An Evaluated Paper",
    }
    evaluation_rows = [
        {
            "id": "1",
            "paper_id": "9",
            "model_name": "Agent | One",
            "metrics": {"Resolved": 55.5},
            "best_metric": "Resolved",
            "best_rank": 1,
            "task_name": "Coding Agents",
            "dataset_name": "SWE-Bench Pro",
            "is_open": True,
            "result_url": "https://example.test/result-one",
        },
        {
            "id": "2",
            "paper_id": "9",
            "model_name": "Agent Two",
            "harness": "verified",
            "metrics": {"Accuracy": 50},
            "best_metric": "Accuracy",
            "best_rank": None,
            "task_name": "Agents",
            "dataset_name": "Toolathlon",
            "is_open": False,
            "source_url": "https://example.test/result-two",
        },
    ]

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            if path.startswith("papers/"):
                payload = paper_payload
            else:
                payload = {
                    "count": 2,
                    "results": [evaluation_rows[params["page"] - 1]],
                }
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["paper", "info", "2607.24653", "--include-evals"]) == 0

    assert calls == [
        ("papers/2607.24653", {"include_resources": False}),
        (
            "evaluations/",
            {
                "page": 1,
                "page_size": 100,
                "paper_id": "9",
                "ordering": "-benchmark_popularity",
            },
        ),
        (
            "evaluations/",
            {
                "page": 2,
                "page_size": 100,
                "paper_id": "9",
                "ordering": "-benchmark_popularity",
            },
        ),
    ]
    rendered = output.getvalue()
    assert "\n## Evaluations\n" in rendered
    assert "| Benchmark | Model | Scores | Rank | Task | Open | Source |" in rendered
    assert "Agent \\| One" in rendered
    assert "Resolved: 55.5" in rendered
    assert "Agent Two (verified)" in rendered
    assert (
        "| — | Agents | no | [source](<https://example.test/result-two>) |" in rendered
    )


def test_paper_info_include_evals_adds_structured_json(monkeypatch):
    calls = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params):
            calls.append((path, params))
            payload = (
                {"id": "9", "arxiv_id": "2607.24653", "title": "Paper"}
                if path.startswith("papers/")
                else {"count": 0, "results": []}
            )
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["paper", "info", "2607.24653", "--include-evals", "--json"]) == 0

    data = json.loads(output.getvalue())["data"]
    assert data["evaluations"] == {"count": 0, "results": []}
    assert calls[-1][0] == "evaluations/"


def test_paper_lineage_renders_linked_markdown_sections(monkeypatch):
    payload = {
        "paper": {
            "reference": "2307.09288",
            "title": "Llama 2: Open Foundation and Fine-Tuned Chat Models",
        },
        "predecessors": [
            {
                "reference": "2302.13971",
                "title": "LLaMA: Open and Efficient Foundation Language Models",
            }
        ],
        "successors": [],
    }

    class Client:
        def __init__(self):
            pass

        def get(self, path):
            assert path == "research/papers/2307.09288/lineage"
            return Response(json.dumps(payload).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["paper", "lineage", "list", "2307.09288"]) == 0

    assert output.getvalue() == (
        "# Paper lineage\n"
        "\n"
        "## Paper\n"
        "\n"
        "- [Llama 2: Open Foundation and Fine-Tuned Chat Models]"
        "(https://paperswithcode.co/paper/2307.09288) (`2307.09288`)\n"
        "\n"
        "## Predecessors\n"
        "\n"
        "- [LLaMA: Open and Efficient Foundation Language Models]"
        "(https://paperswithcode.co/paper/2302.13971) (`2302.13971`)\n"
        "\n"
        "## Successors\n"
        "\n"
        "- No explicit catalog links (this does not mean none exist)\n"
    )


def test_json_schema_and_errors_use_stable_streams(monkeypatch):
    class Client:
        def __init__(self):
            pass

        def get(self, _path, _params):
            return Response(b'{"count":0,"results":[]}', {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    errors = io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        assert main(["search", "none", "--json"]) == 0
    assert json.loads(output.getvalue())["schema_version"] == "v1"
    assert errors.getvalue() == ""


def test_paper_read_supports_markdown_and_versioned_json(monkeypatch):
    paths = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            paths.append((path, params))
            return Response(b"# Paper\n\nBody", {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["paper", "read", "2501.01234"]) == 0
    assert output.getvalue() == "# Paper\n\nBody\n"

    output = io.StringIO()
    with redirect_stdout(output):
        assert main(["paper", "read", "2501.01234", "--json"]) == 0
    payload = json.loads(output.getvalue())
    assert payload == {
        "schema_version": "v1",
        "data": {"paper": "2501.01234", "markdown": "# Paper\n\nBody"},
    }
    assert paths == [
        ("research/papers/2501.01234/read", None),
        ("research/papers/2501.01234/read", None),
    ]


def test_transport_is_anonymous_by_default(monkeypatch):
    requests = []

    class HTTPResponse(io.BytesIO):
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    def fake_urlopen(request, *, timeout):
        requests.append(request)
        assert timeout == 30
        return HTTPResponse(b"# Public paper\n")

    monkeypatch.delenv("PWC_API_URL", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    response = Client("https://example.test/api/v1").get(
        "research/papers/2501.01234/read"
    )

    assert response.body == b"# Public paper\n"
    assert requests[0].full_url.endswith("/api/v1/research/papers/2501.01234/read")
    assert requests[0].get_header("Authorization") is None


def test_transport_timeout_is_configurable_without_changing_the_default(monkeypatch):
    observed = []

    class HTTPResponse(io.BytesIO):
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    def fake_urlopen(_request, *, timeout):
        observed.append(timeout)
        return HTTPResponse(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    Client("https://example.test/api/v1", timeout=25).get("health")
    Client("https://example.test/api/v1").get("health")

    assert observed == [25, 30]


def test_transport_encodes_repeated_query_parameters(monkeypatch):
    requests = []

    class HTTPResponse(io.BytesIO):
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    def fake_urlopen(request, *, timeout):
        requests.append(request)
        return HTTPResponse(b'{"count":0,"results":[]}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    Client("https://example.test/api/v1").get(
        "papers/", {"author": ["Kaiming He", "@yilundu"]}
    )

    assert requests[0].full_url.endswith(
        "/api/v1/papers/?author=Kaiming+He&author=%40yilundu"
    )


def test_transport_reports_read_timeouts_and_socket_errors_as_transport_errors(
    monkeypatch,
):
    from pwc_cli.transport import TransportError

    failures = iter([TimeoutError("The read operation timed out"), ConnectionResetError(104, "reset")])

    def fake_urlopen(_request, *, timeout):
        raise next(failures)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = Client("https://example.test/api/v1")

    with pytest.raises(TransportError, match="timed out"):
        client.get("health")
    with pytest.raises(TransportError, match="API request failed"):
        client.get("health")


def test_closest_results_rank_by_shared_words_not_search_order():
    from pwc_cli.cli import _closest_names, _exact_entity_match

    candidates = [
        {"name": "Spoken Language Identification"},
        {"name": "Face Recognition"},
        {"name": "Person Re-Identification (Video)"},
        {"name": "Unsupervised Person Re-Identification"},
        {"name": "Image Classification"},
    ]

    assert _closest_names("person re-identification", candidates) == (
        "Person Re-Identification (Video), Unsupervised Person Re-Identification"
    )
    with pytest.raises(ResponseError, match="closest results: Person Re-Identification"):
        _exact_entity_match("person re-identification", candidates, label="Task")


def test_closest_results_omit_unrelated_candidates():
    from pwc_cli.cli import _closest_names, _exact_entity_match

    # Production chat: "FaceNet" suggested WaveNet, and "person
    # re-identification" suggested Spoken Language Identification.
    assert _closest_names("FaceNet", [{"name": "WaveNet"}, {"name": "ResNet"}]) == ""
    assert (
        _closest_names(
            "person re-identification",
            [{"name": "Spoken Language Identification"}, {"name": "Face Recognition"}],
        )
        == ""
    )
    with pytest.raises(ResponseError) as error:
        _exact_entity_match("FaceNet", [{"name": "WaveNet"}], label="Method")
    assert str(error.value) == "Method not found: FaceNet"
    # Near spellings and containment still produce a hint.
    assert _closest_names("Transfomer", [{"name": "Transformer"}]) == "Transformer"
    assert _closest_names("ViT", [{"name": "ViTDet"}]) == ""
    assert _closest_names("Swin", [{"name": "Swin Transformer"}]) == "Swin Transformer"


def test_metric_requests_resolve_through_case_and_common_aliases():
    from pwc_cli.cli import _resolve_metric_name, _select_metric_rows

    available = {"map": "mAP", "fps": "FPS", "top 1 accuracy": "Top 1 Accuracy"}
    assert _resolve_metric_name("AP", available) == "mAP"
    assert _resolve_metric_name("box ap", available) == "mAP"
    assert _resolve_metric_name("top1", available) == "Top 1 Accuracy"
    assert _resolve_metric_name("Top-1 Accuracy", available) == "Top 1 Accuracy"
    assert _resolve_metric_name("fps", available) == "FPS"
    assert _resolve_metric_name("latency", available) is None

    rows = [
        {"model_name": "Fast", "metrics": {"mAP": 58, "FPS": 100}},
        {"model_name": "Slow", "metrics": {"mAP": 62, "FPS": 20}},
    ]
    args = argparse.Namespace(
        require_metrics=["ap"],
        minimum_metrics=[("AP", 60)],
        maximum_metrics=[],
        sort_metric=("ap", "desc"),
        pareto=[],
    )
    assert [row["model_name"] for row in _select_metric_rows(rows, args)] == ["Slow"]
    assert args.sort_metric == ("mAP", "desc")
    assert args.minimum_metrics == [("mAP", 60)]

    unknown = argparse.Namespace(
        require_metrics=[],
        minimum_metrics=[],
        maximum_metrics=[],
        sort_metric=("latency", "desc"),
        pareto=[],
    )
    with pytest.raises(UsageError, match="unknown metric\\(s\\): latency; available metrics: FPS, mAP"):
        _select_metric_rows(rows, unknown)


def test_metric_requests_resolve_by_containment_and_alias_containment():
    from pwc_cli.cli import _resolve_metric_name

    # Requests seen from chat agents against production leaderboards.
    assert (
        _resolve_metric_name("D4RL Normalized Score", {"normalized score": "Normalized Score"})
        == "Normalized Score"
    )
    assert _resolve_metric_name("Overall", {"geneval score": "GenEval Score"}) == "GenEval Score"
    assert _resolve_metric_name("Score", {"dpg-bench score": "DPG-Bench Score"}) == "DPG-Bench Score"
    assert _resolve_metric_name("Pass@1", {"accuracy": "Accuracy"}) == "Accuracy"
    assert _resolve_metric_name("Pass Rate", {"success rate": "Success Rate"}) == "Success Rate"
    mvtec = {
        "detection auroc": "Detection AUROC",
        "segmentation auroc": "Segmentation AUROC",
        "detection ap": "Detection AP",
    }
    assert _resolve_metric_name("image-level AUROC", mvtec) == "Detection AUROC"
    assert _resolve_metric_name("pixel-level AUROC", mvtec) == "Segmentation AUROC"
    # Ambiguous or unrelated requests still surface the leaderboard's names.
    assert _resolve_metric_name("AUROC", mvtec) is None
    assert (
        _resolve_metric_name(
            "F-score",
            {"mean f1 (advanced)": "Mean F1 (Advanced)", "mean f1 (intermediate)": "Mean F1 (Intermediate)"},
        )
        is None
    )
    assert _resolve_metric_name("latency", {"map": "mAP"}) is None


def test_entity_names_match_ignoring_punctuation_and_trailing_acronyms():
    from pwc_cli.cli import _exact_entity_match, _task_match, _without_abbreviation

    methods = [
        {"name": "Mixture-of-Experts (MoE)", "slug": "moe"},
        {"name": "Vision Transformer (ViT)", "slug": "vit"},
    ]
    assert _exact_entity_match("mixture of experts", methods, label="Method")["slug"] == "moe"
    assert _exact_entity_match("vision transformer", methods, label="Method")["slug"] == "vit"
    with pytest.raises(ResponseError, match="Method not found: experts"):
        _exact_entity_match("experts", methods, label="Method")

    tasks = [
        {"name": "Time Series Forecasting", "slug": "time-series-forecasting"},
        {"name": "Person Re-Identification (Video)", "slug": "person-re-identification-video"},
        {"name": "Unsupervised Person Re-Identification", "slug": "unsupervised-person-re-identification"},
    ]
    assert _task_match("time-series forecasting", tasks)["slug"] == "time-series-forecasting"
    # "(Video)" qualifies the task instead of abbreviating it, so the bare name
    # must not silently pick the video variant.
    assert _task_match("person re-identification", tasks) is None
    # Two candidates that normalize alike stay unresolved.
    assert (
        _task_match(
            "image-classification",
            [{"name": "Image Classification"}, {"name": "Image, Classification"}],
        )
        is None
    )

    assert (
        _without_abbreviation("Physics-Informed Neural Networks (PINNs)")
        == "Physics-Informed Neural Networks"
    )
    assert _without_abbreviation("Aspect-Based Sentiment Analysis (ABSA)") == "Aspect-Based Sentiment Analysis"
    assert _without_abbreviation("Person Re-Identification (Video)") is None
    assert _without_abbreviation("MVTec AD (Unified Multi-Class)") is None
    assert _without_abbreviation("Knowledge Distillation") is None


PUBLIC_METADATA = {
    "in_catalog": False,
    "catalog_id": None,
    "catalog_url": None,
    "metadata_source": "huggingface",
    "note": "Not indexed on Papers With Code.",
    "id": "2610.18869",
    "arxiv_id": "2610.18869",
    "doi": None,
    "title": "A Paper Outside The Catalog",
    "authors": ["Ada Lovelace", "Alan Turing"],
    "abstract": "An abstract.",
    "published": "2026-10-12",
    "url": "https://arxiv.org/abs/2610.18869",
    "pdf_url": "https://arxiv.org/pdf/2610.18869",
    "hf_url": "https://huggingface.co/papers/2610.18869",
    "repositories": [],
    "project_pages": [],
    "available_at": [
        {"label": "arXiv", "url": "https://arxiv.org/abs/2610.18869", "kind": "abstract"},
        {"label": "Hugging Face Papers", "url": "https://huggingface.co/papers/2610.18869", "kind": "huggingface"},
    ],
}


def _outside_catalog_client(public):
    paths = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            paths.append(path)
            if path.endswith("/public-metadata"):
                if path in public:
                    return Response(json.dumps(public[path]).encode(), {})
                raise HTTPStatusError(404, '{"detail":"Paper not found"}')
            if path in {"papers/1706.03762", "research/papers/1706.03762/read"}:
                if path.endswith("/read"):
                    return Response(b"# Attention\n", {})
                return Response(
                    json.dumps({"id": "755", "title": "Attention Is All You Need"}).encode(),
                    {},
                )
            if path == "papers/search":
                return Response(json.dumps({"results": []}).encode(), {})
            raise HTTPStatusError(404, '{"detail":"Paper not found"}')

    return Client, paths


@pytest.mark.parametrize("command", ["info", "read"])
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_paper_outside_the_catalog_shows_where_it_is_available(
    monkeypatch, command, json_flag
):
    Client, paths = _outside_catalog_client(
        {"papers/2610.18869/public-metadata": PUBLIC_METADATA}
    )
    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        assert main(["paper", command, "2610.18869", *json_flag]) == 5

    assert output.getvalue() == ""
    assert errors.getvalue() == (
        "Not indexed on Papers With Code — available at:\n"
        "- arXiv: https://arxiv.org/abs/2610.18869\n"
        "- Hugging Face Papers: https://huggingface.co/papers/2610.18869\n"
        "\n"
        "title: A Paper Outside The Catalog\n"
        "published: 2026-10-12\n"
        "authors: Ada Lovelace, Alan Turing\n"
        "metadata_source: huggingface\n"
        "\n"
        "## Abstract\n"
        "\n"
        "An abstract.\n"
        "\n"
        "pwc: Paper not indexed on Papers With Code: 2610.18869\n"
    )
    assert paths[-1] == "papers/2610.18869/public-metadata"


def test_paper_title_outside_the_catalog_exits_not_found(monkeypatch):
    path = "papers/Some%20Unindexed%20Title/public-metadata"
    Client, _paths = _outside_catalog_client({path: PUBLIC_METADATA})
    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    errors = io.StringIO()
    with redirect_stdout(io.StringIO()), redirect_stderr(errors):
        assert main(["paper", "info", "Some Unindexed Title"]) == 5

    assert errors.getvalue().startswith("Not indexed on Papers With Code — available at:\n")
    assert errors.getvalue().endswith(
        "pwc: Paper title not found: Some Unindexed Title\n"
    )


def test_paper_unknown_everywhere_prints_the_api_detail(monkeypatch):
    Client, paths = _outside_catalog_client({})
    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    errors = io.StringIO()
    with redirect_stdout(io.StringIO()), redirect_stderr(errors):
        assert main(["paper", "info", "2610.99999"]) == 5

    assert errors.getvalue() == "pwc: Paper not found\n"
    assert paths == ["papers/2610.99999", "papers/2610.99999/public-metadata"]


@pytest.mark.parametrize(
    ("command", "expected"),
    [("info", "title: Attention Is All You Need\n"), ("read", "# Attention\n")],
)
def test_paper_reference_the_api_finds_in_the_catalog_is_retried(
    monkeypatch, command, expected
):
    # The CLI resolves only IDs and titles; the API also maps arXiv URLs.
    url = "https://arxiv.org/abs/1706.03762v7"
    record = {**PUBLIC_METADATA, "in_catalog": True, "catalog_id": "755",
              "arxiv_id": "1706.03762"}
    Client, _paths = _outside_catalog_client(
        {f"papers/{url}/public-metadata": record}
    )
    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        assert main(["paper", command, url]) == 0

    assert expected in output.getvalue()
    assert errors.getvalue() == ""


def test_embedded_paper_queries_do_not_call_the_public_metadata_api():
    from pwc_cli.queries import query

    Client, paths = _outside_catalog_client(
        {"papers/2610.18869/public-metadata": PUBLIC_METADATA}
    )
    with pytest.raises(HTTPStatusError):
        query(("paper", "info"), {"paper": "2610.18869"}, Client())
    assert not any(path.endswith("/public-metadata") for path in paths)


def _routed_client(routes, calls=None):
    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            if calls is not None:
                calls.append((path, params))
            route = routes[path]
            if isinstance(route, Exception):
                raise route
            return Response(json.dumps(route).encode(), {})

    return Client


def test_api_not_found_exits_five_with_the_readable_detail(monkeypatch, capsys):
    detail = {
        "detail": "No paper found for identifier '9999.99999'",
        "code": "paper_not_in_catalog",
    }
    Client = _routed_client(
        {
            "papers/9999.99999": HTTPStatusError(404, json.dumps(detail)),
            "papers/9999.99999/public-metadata": HTTPStatusError(404, "{}"),
        }
    )
    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "info", "9999.99999"]) == 5
    assert capsys.readouterr().err == (
        "pwc: No paper found for identifier '9999.99999'\n"
    )


def test_server_failures_keep_exit_three(monkeypatch, capsys):
    Client = _routed_client(
        {"papers/recent": HTTPStatusError(503, '{"detail":"unavailable"}')}
    )
    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "recent"]) == 3
    assert capsys.readouterr().err == (
        'pwc: API request failed (503): {"detail":"unavailable"}\n'
    )


def test_unknown_entity_name_exits_not_found(monkeypatch, capsys):
    Client = _routed_client(
        {"conferences/": {"results": [{"name": "NeurIPS 2025", "slug": "neurips-2025"}]}}
    )
    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["conference", "--name", "NeurIPS 2099"]) == 5
    assert capsys.readouterr().err == (
        "pwc: Conference not found: NeurIPS 2099; closest results: NeurIPS 2025\n"
    )


def _paper_list_payload(results, **applied):
    return {"count": len(results), "results": results, "applied_filters": applied}


def test_paper_list_rejects_an_unknown_conference_with_no_results(
    monkeypatch, capsys
):
    calls = []
    Client = _routed_client(
        {
            "papers/": _paper_list_payload([], conference="NeurIPS 2099"),
            "conferences/": {
                "results": [
                    {"name": "NeurIPS 2025", "slug": "neurips-2025"},
                    {"name": "CVPR 2025", "slug": "cvpr-2025"},
                ]
            },
        },
        calls,
    )
    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "list", "--conference", "NeurIPS 2099"]) == 5
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "pwc: Conference not found: NeurIPS 2099; closest results: NeurIPS 2025\n"
    )
    assert [path for path, _params in calls] == ["papers/", "conferences/"]


def test_paper_list_keeps_empty_results_for_a_known_conference(monkeypatch, capsys):
    Client = _routed_client(
        {
            "papers/": _paper_list_payload([], conference="NeurIPS"),
            "conferences/": {
                "results": [
                    {"name": "NeurIPS 2025", "slug": "neurips-2025", "short_name": "NeurIPS"}
                ]
            },
        }
    )
    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "list", "--conference", "NeurIPS"]) == 0
    assert capsys.readouterr().out == "id\ttitle\tyear\tcitations\n"


def test_paper_list_skips_filter_lookups_when_results_exist(monkeypatch, capsys):
    calls = []
    Client = _routed_client(
        {
            "papers/": _paper_list_payload(
                [{"arxiv_id": "2501.00001", "title": "A Paper"}],
                conference="Unlisted Venue",
            )
        },
        calls,
    )
    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "list", "--conference", "Unlisted Venue"]) == 0
    assert [path for path, _params in calls] == ["papers/"]


def test_paper_list_unknown_task_suggests_close_names(monkeypatch, capsys):
    tasks = {
        "count": 1,
        "results": [{"id": "1", "name": "Image Classification", "slug": "image-classification"}],
    }
    Client = _routed_client(
        {
            "papers/": HTTPStatusError(
                404, '{"detail":"Task \'Imag Classifcation\' not found"}'
            ),
            "tasks/": tasks,
        }
    )
    monkeypatch.setattr("pwc_cli.cli.Client", Client)

    assert main(["paper", "list", "--task", "Imag Classifcation"]) == 5
    assert capsys.readouterr().err == (
        "pwc: Task not found: Imag Classifcation; "
        "closest results: Image Classification\n"
    )


def test_paper_info_shows_taxonomy_tldr_and_proceeding(monkeypatch, capsys):
    payload = {
        "arxiv_id": "1706.03762",
        "title": "Attention Is All You Need",
        "conference": "attention-is-all-you-need-1",
        "conference_name": None,
        "proceeding": "NeurIPS 2017 12",
        "tasks": [{"name": "Machine Translation"}, {"name": "Language Modeling"}],
        "methods": [{"name": "Transformer"}, {"slug": "adam"}],
        "tldr": "Attention alone suffices.",
    }
    monkeypatch.setattr(
        "pwc_cli.cli.Client", _routed_client({"papers/1706.03762": payload})
    )

    assert main(["paper", "info", "1706.03762"]) == 0
    output = capsys.readouterr().out
    assert "attention-is-all-you-need-1" not in output
    assert output.startswith(
        "id: 1706.03762\n"
        "title: Attention Is All You Need\n"
        "conference: NeurIPS 2017\n"
        "tasks: Machine Translation, Language Modeling\n"
        "methods: Transformer, adam\n"
        "official_implementation: false\n"
        "tldr: Attention alone suffices.\n"
    )


def test_paper_info_prefers_the_linked_conference_name(monkeypatch, capsys):
    payload = {
        "arxiv_id": "2501.00001",
        "conference": "cvpr-2025",
        "conference_name": "CVPR 2025",
        "proceeding": "CVPR 2025 Oral",
    }
    monkeypatch.setattr(
        "pwc_cli.cli.Client", _routed_client({"papers/2501.00001": payload})
    )

    assert main(["paper", "info", "2501.00001"]) == 0
    output = capsys.readouterr().out
    assert "conference: CVPR 2025\nproceeding: CVPR 2025 Oral\n" in output


def test_paper_info_caps_listed_repositories(monkeypatch, capsys):
    repositories = [
        {"url": f"https://github.com/example/repo-{index}", "is_official": False}
        for index in range(14)
    ]
    repositories.append({"url": "https://github.com/example/official", "is_official": True})
    payload = {"arxiv_id": "2501.00001", "repositories": repositories}
    monkeypatch.setattr(
        "pwc_cli.cli.Client", _routed_client({"papers/2501.00001": payload})
    )

    assert main(["paper", "info", "2501.00001", "--include-resources"]) == 0
    section = capsys.readouterr().out.split("## Repositories\n\n")[1]
    lines = section.splitlines()
    assert lines[0] == "- **Official:** https://github.com/example/official"
    assert len(lines) == 11
    assert lines[-1] == "- … and 5 more (use --json for all)"

    assert main(["paper", "info", "2501.00001", "--include-resources", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["data"]["repositories"]) == 15


class RoutedClient:
    """Answer each path from a table; record every request."""

    routes: dict = {}
    requests: list = []

    def __init__(self):
        pass

    def get(self, path, params=None):
        type(self).requests.append((path, params))
        route = type(self).routes[path]
        if isinstance(route, Exception):
            raise route
        body, headers = route if isinstance(route, tuple) else (route, {})
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return Response(body, headers)


def _routed(monkeypatch, routes):
    RoutedClient.routes = routes
    RoutedClient.requests = []
    monkeypatch.setattr("pwc_cli.cli.Client", RoutedClient)
    return RoutedClient.requests


def test_unknown_option_reports_the_subcommand_usage(monkeypatch, capsys):
    with pytest.raises(SystemExit) as raised:
        main(["framework", "list", "--platform", "gpu", "--bogus", "3"])
    assert raised.value.code == 2
    error = capsys.readouterr().err
    assert "usage: pwc framework list" in error
    assert "pwc framework list: error: unrecognized arguments: --bogus 3" in error


def test_every_list_command_accepts_page_and_page_size_or_limit():
    parser = build_parser()
    for command in (
        ["paper", "list"],
        ["paper", "evaluations", "1706.03762"],
        ["task", "list"],
        ["method", "list"],
        ["conference", "list"],
        ["organization", "list"],
        ["framework", "list"],
        ["benchmark", "list"],
    ):
        for flag in ("--page-size", "--limit"):
            args = parser.parse_args([*command, "--page", "2", flag, "3"])
            assert (args.page, args.page_size) == (2, 3), command
    for command in (["search", "q"], ["paper", "recent"], ["paper", "trending"]):
        assert parser.parse_args([*command, "--page-size", "3"]).limit == 3


def test_organization_list_is_paginated(monkeypatch, capsys):
    organizations = [
        {"id": str(index), "slug": f"org-{index}", "name": f"Org {index}"}
        for index in range(5)
    ]
    _routed(monkeypatch, {"organizations/": {"count": 5, "results": organizations}})
    assert main(["organization", "list", "--page", "2", "--limit", "2", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data == {
        "count": 5,
        "page": 2,
        "next_page": 3,
        "results": organizations[2:4],
    }


@pytest.mark.parametrize("query", ["", "   "])
def test_empty_search_query_is_a_usage_error(monkeypatch, capsys, query):
    requests = _routed(monkeypatch, {})
    assert main(["search", query]) == 2
    assert "search query must not be empty" in capsys.readouterr().err
    assert requests == []


def test_unknown_author_exits_not_found_with_suggestions(monkeypatch, capsys):
    _routed(
        monkeypatch,
        {
            "papers/": HTTPStatusError(404, '{"detail":"Author \'Kaiming\' not found"}'),
            "authors/": {
                "count": 2,
                "results": [
                    {"id": "264", "full_name": "Kaiming He"},
                    {"id": "85982", "full_name": "Kaiming Liu"},
                ],
            },
        },
    )
    assert main(["paper", "list", "--author", "Kaiming"]) == 5
    assert capsys.readouterr().err == (
        "pwc: Author not found: Kaiming; closest results: "
        "Kaiming He (--author 264), Kaiming Liu (--author 85982)\n"
    )


def test_paper_read_limits_bytes_and_continues_from_an_offset(monkeypatch, capsys):
    path = "research/papers/2405.04517/read"
    requests = _routed(
        monkeypatch,
        {path: (b"# xLSTM", {"x-pwc-next-offset": "7", "x-pwc-content-version": "v1"})},
    )
    assert main(["paper", "read", "2405.04517", "--max-bytes", "7"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "# xLSTM\n"
    assert captured.err == "# more: rerun with --offset 7\n"
    assert requests == [(path, {"offset": 0, "limit": 7})]

    requests.clear()
    assert main(["paper", "read", "2405.04517", "--offset", "7", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["offset"] == 7 and data["next_offset"] == 7
    assert requests == [
        (path, {"offset": 0, "limit": 1}),
        (path, {"offset": 7, "limit": 262_144, "content_version": "v1"}),
    ]


@pytest.mark.parametrize(
    ("count", "rendered"),
    [
        (1_420_100_000, "1.42B"),
        (2_718_416_384, "2.72B"),
        (7_000_000_000, "7B"),
        (13_000_000_000, "13B"),
        (175_000_000_000, "175B"),
        (124_439_808, "124M"),
        (999_999, "999,999"),
    ],
)
def test_parameter_counts_round_to_three_significant_figures(count, rendered):
    from pwc_cli.cli import _parameter_summary

    assert _parameter_summary({"num_parameters": count}) == rendered


def test_conference_series_name_resolves_to_the_latest_edition(monkeypatch, capsys):
    editions = [
        {"id": "1", "name": "NeurIPS 2025", "slug": "neurips-2025", "short_name": "NeurIPS", "year": 2025},
        {"id": "2", "name": "NeurIPS 2026", "slug": "neurips-2026", "short_name": "NeurIPS", "year": 2026},
    ]
    _routed(
        monkeypatch,
        {
            "conferences/": {"count": 2, "results": editions},
            "conferences/neurips-2026": editions[1],
        },
    )
    assert main(["conference", "--name", "neurips", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["name"] == "NeurIPS 2026"
    assert data["other_editions"] == ["NeurIPS 2025"]


def test_descriptions_print_absolute_site_links(monkeypatch, capsys):
    method = {
        "id": "1",
        "name": "LoRA",
        "slug": "lora",
        "description": "Pairs with [Stable Diffusion](/methods/stable-diffusion).",
    }
    _routed(
        monkeypatch,
        {
            "methods/": {"count": 1, "results": [method]},
            "methods/1": method,
            "areas/": {"count": 0, "results": []},
        },
    )
    assert main(["method", "--name", "LoRA"]) == 0
    assert (
        "[Stable Diffusion](https://paperswithcode.co/methods/stable-diffusion)"
        in capsys.readouterr().out
    )


def test_common_area_names_resolve_to_catalog_areas(monkeypatch):
    areas = {
        "count": 3,
        "results": [
            {"id": "1", "name": "Vision"},
            {"id": "2", "name": "Language"},
            {"id": "6", "name": "Audio"},
        ],
    }
    seen = []

    class Client:
        def __init__(self):
            pass

        def get(self, path, params=None):
            if path == "areas/":
                return Response(json.dumps(areas).encode(), {})
            seen.append(params["area_id"])
            return Response(json.dumps({"count": 0, "results": []}).encode(), {})

    monkeypatch.setattr("pwc_cli.cli.Client", Client)
    with redirect_stdout(io.StringIO()):
        for name in ("Computer Vision", "NLP", "speech", "Vision", "2"):
            assert main(["task", "list", "--area", name, "--json"]) == 0
    assert seen == ["1", "2", "6", "1", "2"]


def test_an_area_named_like_an_alias_wins_over_the_alias():
    from pwc_cli.cli import _area_target

    assert _area_target("Text", [("1", "Vision"), ("9", "Text")]) == "text"
    assert _area_target("Computer Vision", [("1", "Vision")]) == "vision"
    assert _area_target(" CV ", [("1", "Vision")]) == "vision"
