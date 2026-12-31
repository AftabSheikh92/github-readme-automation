"""Unit tests for scripts/sync_gitdiagram.py."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import sync_gitdiagram as sg


def _cfg(**overrides) -> sg.Config:
    cfg = sg.Config()
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def test_build_gitdiagram_block_format() -> None:
    block = sg.build_gitdiagram_block("Alice", "my-app", _cfg())
    expected = (
        "<!-- GITDIAGRAM:START -->\n"
        "## 🏗️ Architecture\n\n"
        "[![Architecture Diagram](https://gitdiagram.com/Alice/my-app/diagram.png)]"
        "(https://gitdiagram.com/Alice/my-app?utm_source=readme&utm_medium=picture)\n"
        "<!-- GITDIAGRAM:END -->"
    )
    assert block == expected


def test_plan_creates_minimal_readme_when_missing() -> None:
    status, content = sg.plan_readme_update(
        None, "Alice", "my-app", "Cool project", _cfg()
    )
    assert status == "create"
    assert content is not None
    assert content.startswith("# my-app\n\nCool project\n\n<!-- GITDIAGRAM:START -->")


def test_plan_inserts_after_intro_and_before_first_section() -> None:
    readme = (
        "# My App\n\n"
        "[![CI](https://img.shields.io/badge/ci-pass-green)](https://example.com)\n\n"
        "A fast CLI tool for devs.\n\n"
        "## Installation\n\n"
        "```bash\npip install my-app\n```\n"
    )
    status, updated = sg.plan_readme_update(readme, "Alice", "my-app", "", _cfg())
    assert status == "update"
    assert updated is not None
    arch_pos = updated.index("<!-- GITDIAGRAM:START -->")
    intro_pos = updated.index("A fast CLI tool for devs.")
    install_pos = updated.index("## Installation")
    assert intro_pos < arch_pos < install_pos


def test_plan_is_idempotent_when_already_configured() -> None:
    readme = (
        "# My App\n\n"
        + sg.build_gitdiagram_block("Alice", "my-app", _cfg())
        + "\n\n## Usage\n"
    )
    status, updated = sg.plan_readme_update(readme, "Alice", "my-app", "", _cfg())
    assert status == "already_configured"
    assert updated is None


def test_plan_updates_managed_block_on_repo_rename() -> None:
    old_block = sg.build_gitdiagram_block("Alice", "old-name", _cfg())
    readme = f"# New Name\n\n{old_block}\n\n## Usage\n"
    status, updated = sg.plan_readme_update(readme, "Alice", "new-name", "", _cfg())
    assert status == "update"
    assert updated is not None
    assert "Alice/new-name/diagram.png" in updated
    assert "Alice/old-name/diagram.png" not in updated


def test_plan_respects_disable_marker() -> None:
    readme = "# My App\n\n<!-- GITDIAGRAM:DISABLE -->\n\n## Usage\n"
    status, updated = sg.plan_readme_update(readme, "Alice", "my-app", "", _cfg())
    assert status == "skip_disabled"
    assert updated is None


def test_plan_preserves_custom_architecture_section() -> None:
    readme = "# My App\n\n## Architecture\n\nCustom diagram here.\n"
    status, updated = sg.plan_readme_update(readme, "Alice", "my-app", "", _cfg())
    assert status == "skip_custom_architecture"
    assert updated is None


def test_check_skip_reason_filters_correctly() -> None:
    cfg = _cfg(excluded_repositories=["skip-me"], excluded_patterns=[r"^test-"])
    assert sg.check_skip_reason({"private": True, "size": 10}, cfg) == "private repository"
    assert sg.check_skip_reason({"fork": True, "size": 10}, cfg) == "fork"
    assert sg.check_skip_reason({"archived": True, "size": 10}, cfg) == "archived"
    assert sg.check_skip_reason({"disabled": True, "size": 10}, cfg) == "disabled"
    assert sg.check_skip_reason({"size": 0}, cfg) == "empty repository"
    assert sg.check_skip_reason({"name": "skip-me", "size": 10}, cfg) == "excluded by config"
    assert (
        sg.check_skip_reason({"name": "test-demo", "size": 10}, cfg)
        == "excluded by pattern (^test-)"
    )
    assert sg.check_skip_reason({"name": "valid", "size": 10}, cfg) is None


def test_process_repository_pending_when_diagram_not_ready() -> None:
    client = MagicMock(spec=sg.GitHubClient)
    client.get_readme.return_value = ("README.md", "sha1", "# Demo\n\nIntro\n")
    repo = {
        "name": "demo",
        "full_name": "Alice/demo",
        "html_url": "https://github.com/Alice/demo",
        "default_branch": "main",
        "description": "Demo",
        "owner": {"login": "Alice"},
        "private": False,
        "fork": False,
        "archived": False,
        "disabled": False,
        "size": 10,
    }
    with patch.object(
        sg, "verify_gitdiagram_image", return_value=(False, "GitDiagram diagram not generated yet (HTTP 404)")
    ):
        res = sg.process_repository(client, repo, _cfg(), dry_run=False)
    assert res.status == "pending"
    client.upsert_file.assert_not_called()


def test_process_repository_falls_back_to_pr_on_403() -> None:
    client = MagicMock(spec=sg.GitHubClient)
    client.get_readme.return_value = ("README.md", "sha1", "# Demo\n\nIntro\n")
    client.upsert_file.side_effect = [
        sg.GitHubAPIError(403, "Protected branch"),
        "https://github.com/Alice/demo/commit/abc",
    ]
    client.find_open_pr.return_value = None
    client.get_branch_sha.return_value = "base123"
    client.get_file_sha.return_value = ("sha1", "# Demo\n\nIntro\n")
    client.create_pr.return_value = "https://github.com/Alice/demo/pull/1"

    repo = {
        "name": "demo",
        "full_name": "Alice/demo",
        "html_url": "https://github.com/Alice/demo",
        "default_branch": "main",
        "description": "Demo",
        "owner": {"login": "Alice"},
        "private": False,
        "fork": False,
        "archived": False,
        "disabled": False,
        "size": 10,
    }
    with patch.object(sg, "verify_gitdiagram_image", return_value=(True, "OK")):
        res = sg.process_repository(client, repo, _cfg(), dry_run=False)
    assert res.status == "pr_created"
    assert res.action_url == "https://github.com/Alice/demo/pull/1"


def test_generate_and_upgrade_preview():
    repo = dict(name="demo", full_name="Alice/demo", owner={"login": "Alice"},
                html_url="https://github.com/Alice/demo", private=False, size=1)
    client = MagicMock(spec=sg.GitHubClient)
    client.get_readme.return_value = None
    budget = sg.GenerationBudget()
    missing = (False, "HTTP 404")
    with patch.object(sg, "verify_gitdiagram_image", return_value=missing) as verify, patch.object(sg.requests, "post") as post:
        post.return_value.__enter__.return_value.iter_lines.return_value = [
            b'data: {"status":"complete","diagram":"flowchart TD\\nA --> B"}'
        ]
        sg.process_repository(client, repo, _cfg(), True, budget)
        post.assert_not_called()
        sg.process_repository(client, repo, _cfg(), False, budget)
        content = client.upsert_file.call_args.kwargs["content"]
        assert "```mermaid\nflowchart TD\nA --> B" in content
        client.get_readme.return_value = ("README.md", "sha", content)
        sg.process_repository(client, repo, _cfg(), False, budget)
        client.upsert_file.assert_called_once()
        verify.return_value = (True, "OK")
        sg.process_repository(client, repo, _cfg(), False, budget)
        assert "diagram.png" in client.upsert_file.call_args.kwargs["content"]
        post.assert_called_once()


def test_generation_stops_on_rate_limit():
    budget = sg.GenerationBudget()
    with patch.object(sg.requests, "post") as post:
        response = post.return_value.__enter__.return_value
        response.status_code = 429
        response.raise_for_status.side_effect = sg.requests.HTTPError()
        for name in ("one", "two"):
            assert not sg.generate_diagram("Alice", name, _cfg(), budget)
        post.assert_called_once()


def test_refresh_changes_and_loop_prevention():
    import refresh
    client = MagicMock(spec=sg.GitHubClient)
    repo = dict(full_name="AftabSheikh92/demo", default_branch="main",
                size=2, private=False, visibility="public")
    tree = {"tree": [{"path": "app.py", "mode": "100644", "type": "blob", "sha": "a"}]}
    client.request.return_value.json.return_value = tree
    client.get_readme.return_value = ("README.md", "sha", "# Demo\n")
    with patch.object(sg, "generate_diagram", return_value="flowchart TD\nA --> B") as gen:
        refresh.refresh(client, repo, _cfg(), sg.GenerationBudget())
        updated = client.upsert_file.call_args.args[3]
        assert "A --> B" in updated
        client.get_readme.return_value = ("README.md", "new", updated)
        tree["tree"].append(dict(tree["tree"][0], path="README.md"))
        refresh.refresh(client, repo, _cfg(), sg.GenerationBudget())
        gen.assert_called_once()
        tree["tree"][0]["sha"] = "b"
        refresh.refresh(client, repo, _cfg(), sg.GenerationBudget())
        assert gen.call_count == 2
        assert client.upsert_file.call_args.args[3].count("GITDIAGRAM:START") == 1
        refresh.refresh(client, dict(repo, private=True), _cfg(), sg.GenerationBudget())
        assert gen.call_count == 2
