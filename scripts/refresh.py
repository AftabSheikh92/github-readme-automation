"""Refresh public default-branch diagrams and provision push workflows."""
import hashlib
import json
import os
import re
from pathlib import Path

import sync_gitdiagram as sg

WORKFLOW = ".github/workflows/gitdiagram-refresh.yml"


def workflow(revision):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Expected a pinned automation commit")
    return """# Managed by AftabSheikh92/github-readme-automation
name: Refresh GitDiagram
on:
  push:
    branches: ['**']
    paths-ignore:
      - '**/README.md'
      - 'README.md'
  workflow_dispatch:
permissions:
  contents: write
  pull-requests: write
concurrency:
  group: gitdiagram-refresh
  cancel-in-progress: false
jobs:
  refresh:
    if: >-
      github.repository_owner == 'AftabSheikh92' &&
      !github.event.repository.private && !github.event.repository.fork &&
      github.ref == format('refs/heads/{0}', github.event.repository.default_branch)
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262
        with:
          repository: AftabSheikh92/github-readme-automation
          ref: REVISION
          persist-credentials: false
      - run: python3 -m pip install requests PyYAML
      - run: python3 scripts/refresh.py
        env:
          GH_TOKEN: ${{ github.token }}
""".replace("REVISION", revision)


def fingerprint(tree, readme):
    if tree.get("truncated"):
        raise ValueError("GitHub returned an incomplete tree")
    files = sorted((e["path"], e["mode"], e["sha"]) for e in tree["tree"]
                   if e["type"] != "tree" and e["path"] not in (readme, WORKFLOW))
    return hashlib.sha256(json.dumps(files).encode()).hexdigest()


def refresh(client, repo, cfg, budget, install=False):
    full = repo["full_name"]
    owner, name = full.split("/")
    branch = repo["default_branch"]
    if (owner != "AftabSheikh92" or repo.get("private", True)
            or repo.get("visibility") != "public" or sg.check_skip_reason(repo, cfg)):
        return
    head = client.get_branch_sha(owner, name, branch)
    info = client.get_readme(owner, name, head)
    path, sha, old = info or ("README.md", None, "")
    if not path.lower().endswith(".md"):
        return
    status, planned = sg.plan_readme_update(old, owner, name, repo.get("description") or "", cfg)
    if status.startswith("skip"):
        return
    if install:
        existing = client.get_file_sha(owner, name, WORKFLOW, branch)
        if not existing:
            try:
                client.upsert_file(owner, name, WORKFLOW, workflow(os.environ["GITHUB_SHA"]),
                                   "ci: refresh GitDiagram on code pushes", branch)
                print(full, "installed push workflow")
                return
            except sg.GitHubAPIError as exc:
                print(f"::warning::{full} workflow installation failed: {exc}")
    tree = client.request("GET", f"/repos/{full}/git/trees/{head}", params={"recursive": "1"}).json()
    marker = "<!-- GitDiagram source " + fingerprint(tree, path) + " -->"
    if marker in old:
        print(full, "source unchanged")
        return
    diagram = sg.generate_diagram(owner, name, cfg, budget)
    if not diagram:
        print(f"::warning::{full} generation pending, preserving README")
        return False
    # Use GitDiagram's returned source to avoid a stale cached PNG.
    block = (f"{cfg.start_marker}\n{cfg.heading}\n\n```mermaid\n{diagram}\n```\n\n"
             f"[Open in GitDiagram]({cfg.base_url}/{full})\n{marker}\n{cfg.end_marker}")
    if cfg.start_marker in old and cfg.end_marker in old:
        start = old.index(cfg.start_marker)
        end = old.index(cfg.end_marker, start) + len(cfg.end_marker)
        updated = old[:start] + block + old[end:]
    else:
        updated = planned.replace(sg.build_gitdiagram_block(owner, name, cfg), block, 1)
    if client.get_branch_sha(owner, name, branch) != head:
        print(f"::warning::{full} branch moved during generation, retry on next run")
        return False
    try:
        print(full, client.upsert_file(owner, name, path, updated, "docs: refresh GitDiagram", branch, sha))
    except sg.GitHubAPIError as exc:
        if exc.status_code not in (403, 422):
            raise
        target = cfg.pr_branch_prefix
        client.ensure_branch(owner, name, target, head)
        current = client.get_file_sha(owner, name, path, target)
        if not current or current[1] != updated:
            client.upsert_file(owner, name, path, updated, cfg.commit_message, target,
                               current[0] if current else None)
        if not client.find_open_pr(owner, name, target, branch):
            client.create_pr(owner, name, cfg.pr_title, "Refresh architecture diagram", target, branch)
    return True


if __name__ == "__main__":
    client = sg.GitHubClient(sg.resolve_github_token())
    cfg = sg.Config.from_yaml(Path("config.yml"))
    install = os.environ["GITHUB_REPOSITORY"] == "AftabSheikh92/github-readme-automation"
    if install:
        repos = client.list_owned_repos()
        target = os.getenv("TARGET_REPO")
        if target:
            repos = [r for r in repos if r["full_name"].lower() == target.lower()]
            if not repos:
                raise SystemExit("Unknown repository")
    else:
        repos = [client.request("GET", "/repos/" + os.environ["GITHUB_REPOSITORY"]).json()]
    failed = False
    budget = sg.GenerationBudget()
    for repo in repos:
        try:
            if refresh(client, repo, cfg, budget, install) is False and not install:
                failed = True
        except (sg.GitHubAPIError, ValueError) as exc:
            print("::error::", repo["full_name"], exc)
            failed = True
    raise SystemExit(int(failed))
