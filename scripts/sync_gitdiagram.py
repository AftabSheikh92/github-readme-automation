#!/usr/bin/env python3
"""Automated GitDiagram README architecture preview synchronization."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
import yaml

LOGGER = logging.getLogger("gitdiagram_sync")

GITHUB_API_URL = "https://api.github.com"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

ARCH_HEADING_RE = re.compile(
    r"^\s*#{1,6}\s+(?:[^\w\s]+\s*)?architecture\b", re.IGNORECASE | re.MULTILINE
)
HEADING_RE = re.compile(r"^\s*#{1,6}\s+\S")
HTML_BLOCK_START_RE = re.compile(r"^\s*<(div|p|table|details)\b", re.IGNORECASE)
HTML_BLOCK_END_RE = re.compile(r"</(div|p|table|details)>\s*$", re.IGNORECASE)
BADGE_LINE_RE = re.compile(
    r"^\s*(?:\[!\[[^\]]*\]\([^)]+\)\]\([^)]+\)|!\[[^\]]*\]\([^)]+\)|<a\b|<img\b)",
    re.IGNORECASE,
)


@dataclass
class Config:
    """Runtime configuration loaded from YAML."""

    base_url: str = "https://gitdiagram.com"
    utm_source: str = "readme"
    utm_medium: str = "picture"
    heading: str = "## 🏗️ Architecture"
    start_marker: str = "<!-- GITDIAGRAM:START -->"
    end_marker: str = "<!-- GITDIAGRAM:END -->"
    disable_marker: str = "<!-- GITDIAGRAM:DISABLE -->"
    request_timeout_seconds: int = 15
    verify_diagram_image: bool = True
    commit_message: str = "docs: add interactive GitDiagram architecture preview"
    pr_branch_prefix: str = "docs/gitdiagram-preview"
    pr_title: str = "docs: add interactive GitDiagram architecture preview"
    include_forks: bool = False
    include_archived: bool = False
    include_disabled: bool = False
    include_private: bool = False
    include_empty: bool = False
    max_retries: int = 3
    retry_backoff_seconds: float = 2.0
    excluded_repositories: list[str] = field(default_factory=list)
    excluded_patterns: list[str] = field(default_factory=list)

    @classmethod
    def from_yaml(cls, path: Path) -> "Config":
        """Load configuration from a YAML file, falling back to defaults."""
        if not path.exists():
            return cls()
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        gd = raw.get("gitdiagram", {})
        gh = raw.get("github", {})
        ex = raw.get("exclusions", {})
        return cls(
            base_url=str(gd.get("base_url", cls.base_url)).rstrip("/"),
            utm_source=str(gd.get("utm_source", cls.utm_source)),
            utm_medium=str(gd.get("utm_medium", cls.utm_medium)),
            heading=str(gd.get("heading", cls.heading)),
            start_marker=str(gd.get("start_marker", cls.start_marker)),
            end_marker=str(gd.get("end_marker", cls.end_marker)),
            disable_marker=str(gd.get("disable_marker", cls.disable_marker)),
            request_timeout_seconds=int(
                gd.get("request_timeout_seconds", cls.request_timeout_seconds)
            ),
            verify_diagram_image=bool(
                gd.get("verify_diagram_image", cls.verify_diagram_image)
            ),
            commit_message=str(gh.get("commit_message", cls.commit_message)),
            pr_branch_prefix=str(gh.get("pr_branch_prefix", cls.pr_branch_prefix)),
            pr_title=str(gh.get("pr_title", cls.pr_title)),
            include_forks=bool(gh.get("include_forks", cls.include_forks)),
            include_archived=bool(gh.get("include_archived", cls.include_archived)),
            include_disabled=bool(gh.get("include_disabled", cls.include_disabled)),
            include_private=bool(gh.get("include_private", cls.include_private)),
            include_empty=bool(gh.get("include_empty", cls.include_empty)),
            max_retries=int(gh.get("max_retries", cls.max_retries)),
            retry_backoff_seconds=float(
                gh.get("retry_backoff_seconds", cls.retry_backoff_seconds)
            ),
            excluded_repositories=[str(r) for r in ex.get("repositories", [])],
            excluded_patterns=[str(p) for p in ex.get("patterns", [])],
        )


@dataclass
class RepoResult:
    """Outcome record for a single repository."""

    name: str
    full_name: str
    repo_url: str
    gitdiagram_url: str
    default_branch: str
    status: str  # updated, pr_created, pr_exists, already_configured, skipped, pending, failed, dry_run_*
    action_url: str = ""
    reason: str = ""


class GitHubAPIError(RuntimeError):
    """Raised on unrecoverable GitHub API errors."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"GitHub API HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message


class GitHubClient:
    """Minimal, rate-limit-aware GitHub REST API v3 client."""

    def __init__(
        self,
        token: str,
        timeout: int = 15,
        max_retries: int = 3,
        retry_backoff: float = 2.0,
    ) -> None:
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "github-readme-automation/1.0",
            }
        )

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> requests.Response:
        """Execute an HTTP request with retry and rate-limit handling."""
        url = (
            path_or_url
            if path_or_url.startswith("https://")
            else f"{GITHUB_API_URL}{path_or_url}"
        )
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                if attempt >= self.max_retries:
                    raise GitHubAPIError(0, str(exc)) from exc
                wait = self.retry_backoff * (2**attempt)
                LOGGER.warning("Network error (%s), retrying in %.1fs", exc, wait)
                time.sleep(wait)
                continue

            if resp.status_code == 404 and allow_404:
                return resp

            if resp.status_code in (429, 500, 502, 503, 504) or (
                resp.status_code == 403
                and resp.headers.get("X-RateLimit-Remaining") == "0"
            ):
                if attempt < self.max_retries:
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        wait = min(float(retry_after), 60.0)
                    else:
                        wait = self.retry_backoff * (2**attempt)
                    LOGGER.warning(
                        "GitHub API %s on %s, retrying in %.1fs",
                        resp.status_code,
                        url,
                        wait,
                    )
                    time.sleep(wait)
                    continue

            if not resp.ok:
                try:
                    msg = resp.json().get("message", resp.text)
                except ValueError:
                    msg = resp.text
                raise GitHubAPIError(resp.status_code, msg)
            return resp

        raise GitHubAPIError(0, "Exhausted retries")

    def get_authenticated_user(self) -> str:
        """Return the login of the authenticated GitHub user."""
        return str(self.request("GET", "/user").json()["login"])

    def list_owned_repos(self) -> list[dict[str, Any]]:
        """Fetch all repositories owned by the authenticated user using pagination."""
        repos: list[dict[str, Any]] = []
        url: str | None = "/user/repos"
        params: dict[str, Any] | None = {"affiliation": "owner", "per_page": 100}
        while url:
            resp = self.request("GET", url, params=params)
            repos.extend(resp.json())
            params = None  # Next URL already includes query parameters
            url = self._parse_next_link(resp.headers.get("Link", ""))
        return repos

    @staticmethod
    def _parse_next_link(link_header: str) -> str | None:
        for part in link_header.split(","):
            segs = [s.strip() for s in part.split(";")]
            if len(segs) >= 2 and 'rel="next"' in segs[1:]:
                return segs[0].strip("<>")
        return None

    def get_readme(
        self, owner: str, repo: str, ref: str
    ) -> tuple[str, str, str] | None:
        """Return (path, sha, decoded_content) or None if no README exists."""
        resp = self.request(
            "GET",
            f"/repos/{owner}/{repo}/readme",
            params={"ref": ref},
            allow_404=True,
        )
        if resp.status_code == 404:
            return None
        data = resp.json()
        raw_b64 = data.get("content", "")
        content = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
        return str(data["path"]), str(data["sha"]), content

    def get_file_sha(
        self, owner: str, repo: str, path: str, ref: str
    ) -> tuple[str, str] | None:
        """Return (sha, content) for a specific file on ref, or None if missing."""
        resp = self.request(
            "GET",
            f"/repos/{owner}/{repo}/contents/{quote(path)}",
            params={"ref": ref},
            allow_404=True,
        )
        if resp.status_code == 404:
            return None
        data = resp.json()
        content = base64.b64decode(data.get("content", "")).decode(
            "utf-8", errors="replace"
        )
        return str(data["sha"]), content

    def upsert_file(
        self,
        owner: str,
        repo: str,
        path: str,
        content: str,
        message: str,
        branch: str,
        sha: str | None = None,
    ) -> str:
        """Create or update a file on a branch and return the commit HTML URL."""
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        body: dict[str, Any] = {
            "message": message,
            "content": encoded,
            "branch": branch,
        }
        if sha:
            body["sha"] = sha
        resp = self.request(
            "PUT", f"/repos/{owner}/{repo}/contents/{quote(path)}", json_body=body
        )
        return str(resp.json()["commit"]["html_url"])

    def get_branch_sha(self, owner: str, repo: str, branch: str) -> str:
        """Return the commit SHA of the given branch."""
        resp = self.request(
            "GET", f"/repos/{owner}/{repo}/git/ref/heads/{quote(branch, safe='')}"
        )
        return str(resp.json()["object"]["sha"])

    def ensure_branch(
        self, owner: str, repo: str, new_branch: str, base_sha: str
    ) -> None:
        """Create a branch if it does not already exist."""
        existing = self.request(
            "GET",
            f"/repos/{owner}/{repo}/git/ref/heads/{quote(new_branch, safe='')}",
            allow_404=True,
        )
        if existing.status_code == 200:
            return
        self.request(
            "POST",
            f"/repos/{owner}/{repo}/git/refs",
            json_body={"ref": f"refs/heads/{new_branch}", "sha": base_sha},
        )

    def find_open_pr(
        self, owner: str, repo: str, head_branch: str, base_branch: str
    ) -> dict[str, Any] | None:
        """Find an open PR from owner:head_branch into base_branch."""
        resp = self.request(
            "GET",
            f"/repos/{owner}/{repo}/pulls",
            params={
                "state": "open",
                "head": f"{owner}:{head_branch}",
                "base": base_branch,
            },
        )
        pulls = resp.json()
        return pulls[0] if pulls else None

    def create_pr(
        self,
        owner: str,
        repo: str,
        title: str,
        body: str,
        head: str,
        base: str,
    ) -> str:
        """Open a pull request and return its HTML URL."""
        resp = self.request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            json_body={"title": title, "body": body, "head": head, "base": base},
        )
        return str(resp.json()["html_url"])


def resolve_github_token() -> str:
    """Resolve GitHub token from environment or authenticated gh CLI."""
    for env_var in ("GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(env_var, "").strip()
        if token:
            return token
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        token = proc.stdout.strip()
        if token:
            return token
    except (OSError, subprocess.SubprocessError):
        pass
    raise RuntimeError(
        "No GitHub token found. Set GH_TOKEN/GITHUB_TOKEN or authenticate with 'gh auth login'."
    )


def build_gitdiagram_block(owner: str, repo: str, cfg: Config) -> str:
    """Build the managed GitDiagram Markdown block for owner/repo."""
    diagram_img = f"{cfg.base_url}/{owner}/{repo}/diagram.png"
    diagram_link = (
        f"{cfg.base_url}/{owner}/{repo}"
        f"?utm_source={cfg.utm_source}&utm_medium={cfg.utm_medium}"
    )
    return (
        f"{cfg.start_marker}\n"
        f"{cfg.heading}\n\n"
        f"[![Architecture Diagram]({diagram_img})]({diagram_link})\n"
        f"{cfg.end_marker}"
    )


def verify_gitdiagram_image(owner: str, repo: str, cfg: Config) -> tuple[bool, str]:
    """Verify that GitDiagram returns a valid PNG image for a public repository."""
    url = f"{cfg.base_url}/{owner}/{repo}/diagram.png"
    try:
        resp = requests.get(
            url,
            timeout=cfg.request_timeout_seconds,
            allow_redirects=True,
            headers={"User-Agent": "github-readme-automation/1.0"},
        )
    except requests.RequestException as exc:
        return False, f"GitDiagram request failed: {exc}"

    if resp.status_code != 200:
        return False, f"GitDiagram diagram not generated yet (HTTP {resp.status_code})"

    content_type = resp.headers.get("Content-Type", "").lower()
    if content_type.split(";")[0].strip() != "image/png":
        return False, f"Unexpected Content-Type from GitDiagram: {content_type or 'none'}"

    if not resp.content or (
        "png" in content_type and not resp.content.startswith(PNG_MAGIC)
    ):
        return False, "GitDiagram returned empty or invalid PNG payload"

    return True, "OK"


@dataclass
class GenerationBudget:
    remaining: int = 3


def generate_diagram(owner: str, name: str, cfg: Config, budget: GenerationBudget) -> str:
    """Consume GitDiagram's public event stream without forwarding GitHub credentials."""
    if budget.remaining <= 0:
        return ""
    budget.remaining -= 1
    try:
        with requests.post(
            f"{cfg.base_url}/api/generate/stream",
            json={"username": owner, "repo": name},
            timeout=(10, 120), stream=True, allow_redirects=False,
        ) as response:
            if response.status_code == 429:
                budget.remaining = 0
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith(b"data:"):
                    continue
                event = json.loads(line[5:])
                if event.get("status") == "complete":
                    diagram = event.get("diagram") or ""
                    if (diagram.startswith(("flowchart ", "graph "))
                            and "```" not in diagram and "~~~" not in diagram
                            and cfg.end_marker not in diagram and cfg.start_marker not in diagram):
                        return diagram.strip()
                if event.get("status") == "error":
                    LOGGER.warning("Generation failed for %s: %s", name, event.get("errorCode"))
                    break
    except (requests.RequestException, ValueError) as exc:
        LOGGER.warning("Generation failed for %s: %s", name, exc)
    return ""


def check_skip_reason(repo: dict[str, Any], cfg: Config) -> str | None:
    """Return a human-readable skip reason if repo is ineligible, else None."""
    if repo.get("private") and not cfg.include_private:
        return "private repository"
    if repo.get("fork") and not cfg.include_forks:
        return "fork"
    if repo.get("archived") and not cfg.include_archived:
        return "archived"
    if repo.get("disabled") and not cfg.include_disabled:
        return "disabled"
    if int(repo.get("size", 0)) == 0 and not cfg.include_empty:
        return "empty repository"

    name = str(repo.get("name", ""))
    full_name = str(repo.get("full_name", ""))
    if name in cfg.excluded_repositories or full_name in cfg.excluded_repositories:
        return "excluded by config"
    for pattern in cfg.excluded_patterns:
        if re.search(pattern, name) or re.search(pattern, full_name):
            return f"excluded by pattern ({pattern})"
    return None


def _find_insertion_line(lines: list[str]) -> int:
    """Find the best line index to insert the GitDiagram block after intro/badges."""
    n = len(lines)
    i = 0
    seen_title = False
    in_code_fence = False

    # Skip leading blank lines and HTML comments
    while i < n and (not lines[i].strip() or lines[i].strip().startswith("<!--")):
        i += 1

    # Skip centered HTML header block (e.g., <div align="center">...</div>)
    if i < n and HTML_BLOCK_START_RE.match(lines[i]):
        tag = HTML_BLOCK_START_RE.match(lines[i]).group(1).lower()
        close_re = re.compile(rf"</{tag}>\s*$", re.IGNORECASE)
        while i < n:
            if close_re.search(lines[i]):
                i += 1
                break
            i += 1

    # Walk through H1 title, badges, and intro paragraphs until first major section
    while i < n:
        stripped = lines[i].strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_code_fence = not in_code_fence
            i += 1
            continue
        if in_code_fence:
            i += 1
            continue

        if HEADING_RE.match(lines[i]):
            level = len(lines[i].lstrip()) - len(lines[i].lstrip().lstrip("#"))
            if level == 1 and not seen_title:
                seen_title = True
                i += 1
                continue
            # Reached first major documentation section (e.g., ## Features)
            return i

        if stripped == "---" and i > 0:
            return i

        if not stripped or BADGE_LINE_RE.match(lines[i]):
            i += 1
            continue

        # Regular intro text line; keep advancing until next section or HR
        i += 1

    return n


def plan_readme_update(
    existing_content: str | None,
    owner: str,
    repo: str,
    description: str,
    cfg: Config,
) -> tuple[str, str | None]:
    """Compute (status, new_content) for a repository README.

    Returns:
        ("create", content) if no README existed
        ("update", content) if README should be updated
        ("already_configured", None) if managed block is already up to date
        ("skip_disabled", None) if GITDIAGRAM:DISABLE marker is present
        ("skip_custom_architecture", None) if a manual architecture section exists
    """
    block = build_gitdiagram_block(owner, repo, cfg)

    if existing_content is None or not existing_content.strip():
        desc = description.strip() if description else "Repository documentation."
        content = f"# {repo}\n\n{desc}\n\n{block}\n"
        return "create", content

    if cfg.disable_marker in existing_content:
        return "skip_disabled", None

    start_idx = existing_content.find(cfg.start_marker)
    end_idx = existing_content.find(cfg.end_marker)
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        end_full = end_idx + len(cfg.end_marker)
        current_block = existing_content[start_idx:end_full]
        if current_block == block:
            return "already_configured", None
        updated = (
            existing_content[:start_idx] + block + existing_content[end_full:]
        )
        return "update", updated

    # Preserve manually customized architecture sections or manual diagram embeds
    if ARCH_HEADING_RE.search(existing_content) or (
        f"{cfg.base_url}/" in existing_content and "/diagram.png" in existing_content
    ):
        return "skip_custom_architecture", None

    lines = existing_content.splitlines()
    insert_at = _find_insertion_line(lines)

    before = lines[:insert_at]
    after = lines[insert_at:]

    while before and not before[-1].strip():
        before.pop()
    while after and not after[0].strip():
        after.pop(0)

    parts: list[str] = []
    if before:
        parts.append("\n".join(before))
    parts.append(block)
    if after:
        parts.append("\n".join(after))

    new_content = "\n\n".join(parts) + "\n"
    return "update", new_content


def process_repository(
    client: GitHubClient,
    repo_data: dict[str, Any],
    cfg: Config,
    dry_run: bool,
    budget: GenerationBudget | None = None,
) -> RepoResult:
    """Evaluate and optionally update a single GitHub repository."""
    owner = str(repo_data["owner"]["login"])
    name = str(repo_data["name"])
    full_name = str(repo_data["full_name"])
    repo_url = str(repo_data["html_url"])
    default_branch = str(repo_data.get("default_branch") or "main")
    description = str(repo_data.get("description") or "")
    gitdiagram_url = f"{cfg.base_url}/{owner}/{name}"

    skip_reason = check_skip_reason(repo_data, cfg)
    if skip_reason:
        return RepoResult(
            name=name,
            full_name=full_name,
            repo_url=repo_url,
            gitdiagram_url=gitdiagram_url,
            default_branch=default_branch,
            status="skipped",
            reason=skip_reason,
        )

    try:
        readme_info = client.get_readme(owner, name, default_branch)
    except GitHubAPIError as exc:
        return RepoResult(
            name=name,
            full_name=full_name,
            repo_url=repo_url,
            gitdiagram_url=gitdiagram_url,
            default_branch=default_branch,
            status="failed",
            reason=f"Failed to read README: {exc}",
        )

    readme_path = readme_info[0] if readme_info else "README.md"
    readme_sha = readme_info[1] if readme_info else None
    readme_content = readme_info[2] if readme_info else None

    plan_status, new_content = plan_readme_update(
        readme_content, owner, name, description, cfg
    )

    if plan_status == "already_configured":
        return RepoResult(
            name=name,
            full_name=full_name,
            repo_url=repo_url,
            gitdiagram_url=gitdiagram_url,
            default_branch=default_branch,
            status="already_configured",
            reason="GitDiagram preview already up to date",
        )
    if plan_status == "skip_disabled":
        return RepoResult(
            name=name,
            full_name=full_name,
            repo_url=repo_url,
            gitdiagram_url=gitdiagram_url,
            default_branch=default_branch,
            status="skipped",
            reason="Opted out via GITDIAGRAM:DISABLE",
        )
    if plan_status == "skip_custom_architecture":
        return RepoResult(
            name=name,
            full_name=full_name,
            repo_url=repo_url,
            gitdiagram_url=gitdiagram_url,
            default_branch=default_branch,
            status="skipped",
            reason="Existing custom architecture section preserved",
        )

    assert new_content is not None

    if cfg.verify_diagram_image:
        ok, img_reason = verify_gitdiagram_image(owner, name, cfg)
        if not ok:
            managed = (readme_content or "").partition(cfg.start_marker)[2].partition(cfg.end_marker)[0]
            has_inline = "```mermaid" in managed
            diagram = ""
            if ("HTTP 404" in img_reason and not dry_run and budget is not None
                    and not repo_data.get("private", True)
                    and repo_data.get("visibility", "public") == "public"
                    and not has_inline):
                diagram = generate_diagram(owner, name, cfg, budget)
                if diagram:
                    ok, img_reason = verify_gitdiagram_image(owner, name, cfg)
            if not ok and diagram:
                block = build_gitdiagram_block(owner, name, cfg)
                inline = (
                    f"{cfg.start_marker}\n{cfg.heading}\n\n"
                    f"```mermaid\n{diagram}\n```\n\n"
                    f"[Open in GitDiagram]({gitdiagram_url})\n{cfg.end_marker}"
                )
                new_content = new_content.replace(block, inline, 1)
            elif not ok:
                return RepoResult(
                    name=name, full_name=full_name, repo_url=repo_url,
                    gitdiagram_url=gitdiagram_url, default_branch=default_branch,
                    status="already_configured" if has_inline else "pending",
                    reason=img_reason,
                )

    if dry_run:
        return RepoResult(
            name=name,
            full_name=full_name,
            repo_url=repo_url,
            gitdiagram_url=gitdiagram_url,
            default_branch=default_branch,
            status=f"dry_run_{plan_status}",
            reason=f"Would {plan_status} {readme_path} on {default_branch}",
        )

    # Attempt direct commit to default branch; fall back to PR if protected
    try:
        commit_url = client.upsert_file(
            owner=owner,
            repo=name,
            path=readme_path,
            content=new_content,
            message=cfg.commit_message,
            branch=default_branch,
            sha=readme_sha,
        )
        return RepoResult(
            name=name,
            full_name=full_name,
            repo_url=repo_url,
            gitdiagram_url=gitdiagram_url,
            default_branch=default_branch,
            status="updated",
            action_url=commit_url,
        )
    except GitHubAPIError as exc:
        if exc.status_code not in (403, 409, 422):
            return RepoResult(
                name=name,
                full_name=full_name,
                repo_url=repo_url,
                gitdiagram_url=gitdiagram_url,
                default_branch=default_branch,
                status="failed",
                reason=str(exc),
            )
        LOGGER.info(
            "Direct commit to %s/%s (%s) unavailable (%s); falling back to PR",
            owner,
            name,
            default_branch,
            exc.status_code,
        )

    # Pull request fallback
    try:
        pr_branch = cfg.pr_branch_prefix
        existing_pr = client.find_open_pr(owner, name, pr_branch, default_branch)
        base_sha = client.get_branch_sha(owner, name, default_branch)
        client.ensure_branch(owner, name, pr_branch, base_sha)

        branch_file = client.get_file_sha(owner, name, readme_path, pr_branch)
        branch_sha = branch_file[0] if branch_file else None
        branch_content = branch_file[1] if branch_file else None

        if branch_content == new_content and existing_pr:
            return RepoResult(
                name=name,
                full_name=full_name,
                repo_url=repo_url,
                gitdiagram_url=gitdiagram_url,
                default_branch=default_branch,
                status="pr_exists",
                action_url=str(existing_pr["html_url"]),
                reason="Open PR already has latest changes",
            )

        client.upsert_file(
            owner=owner,
            repo=name,
            path=readme_path,
            content=new_content,
            message=cfg.commit_message,
            branch=pr_branch,
            sha=branch_sha,
        )
        if existing_pr:
            pr_url = str(existing_pr["html_url"])
            status = "pr_exists"
        else:
            pr_body = (
                "Automated update to embed the interactive GitDiagram architecture "
                f"preview in `{readme_path}`.\n\n"
                f"- Interactive diagram: {gitdiagram_url}"
            )
            pr_url = client.create_pr(
                owner=owner,
                repo=name,
                title=cfg.pr_title,
                body=pr_body,
                head=pr_branch,
                base=default_branch,
            )
            status = "pr_created"

        return RepoResult(
            name=name,
            full_name=full_name,
            repo_url=repo_url,
            gitdiagram_url=gitdiagram_url,
            default_branch=default_branch,
            status=status,
            action_url=pr_url,
        )
    except GitHubAPIError as exc:
        return RepoResult(
            name=name,
            full_name=full_name,
            repo_url=repo_url,
            gitdiagram_url=gitdiagram_url,
            default_branch=default_branch,
            status="failed",
            reason=f"PR fallback failed: {exc}",
        )


def render_markdown_summary(results: list[RepoResult], dry_run: bool) -> str:
    """Render a Markdown report table and summary counts."""
    counts = {
        "total": len(results),
        "updated": sum(
            1 for r in results if r.status in ("updated", "pr_created", "dry_run_create", "dry_run_update")
        ),
        "already_configured": sum(
            1 for r in results if r.status in ("already_configured", "pr_exists")
        ),
        "skipped": sum(1 for r in results if r.status == "skipped"),
        "pending": sum(1 for r in results if r.status == "pending"),
        "failed": sum(1 for r in results if r.status == "failed"),
    }

    mode = "DRY RUN" if dry_run else "LIVE RUN"
    lines = [
        f"## GitDiagram README Sync Report ({mode})",
        "",
        f"- **Total repositories discovered:** {counts['total']}",
        f"- **Updated / PR created:** {counts['updated']}",
        f"- **Already configured:** {counts['already_configured']}",
        f"- **Skipped:** {counts['skipped']}",
        f"- **Pending diagram generation:** {counts['pending']}",
        f"- **Failed:** {counts['failed']}",
        "",
        "| Repository | Repository URL | GitDiagram URL | Status | Commit / PR URL | Reason |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        action = f"[Link]({r.action_url})" if r.action_url else "-"
        reason = r.reason or "-"
        lines.append(
            f"| `{r.full_name}` | {r.repo_url} | {r.gitdiagram_url} | `{r.status}` | {action} | {reason} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Sync GitDiagram architecture previews into GitHub READMEs."
    )
    parser.add_argument(
        "--config", type=Path, default=Path("config.yml"), help="Path to config.yml"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Discover and evaluate repositories without making changes",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default="",
        help="Optional single repository (owner/repo) to process",
    )
    parser.add_argument(
        "--json-report",
        type=Path,
        default=None,
        help="Optional path to write JSON report",
    )
    parser.add_argument(
        "--summary-md",
        type=Path,
        default=None,
        help="Optional path to append Markdown summary",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    cfg = Config.from_yaml(args.config)
    token = resolve_github_token()
    client = GitHubClient(
        token=token,
        timeout=cfg.request_timeout_seconds,
        max_retries=cfg.max_retries,
        retry_backoff=cfg.retry_backoff_seconds,
    )

    username = client.get_authenticated_user()
    LOGGER.info("Authenticated as GitHub user: %s", username)

    repos = client.list_owned_repos()
    LOGGER.info("Discovered %d owned repositories", len(repos))

    if args.repo:
        repos = [r for r in repos if r["full_name"].lower() == args.repo.lower()]
        if not repos:
            LOGGER.error("Repository %s not found among owned repositories", args.repo)
            return 1

    results: list[RepoResult] = []
    budget = GenerationBudget()
    # Rotate the first candidate so one unsupported project cannot block the queue.
    repos.sort(key=lambda r: r["full_name"].lower())
    offset = int(time.time() // 21600) % max(1, len(repos))
    for repo_data in repos[offset:] + repos[:offset]:
        res = process_repository(client, repo_data, cfg, dry_run=args.dry_run, budget=budget)
        LOGGER.info(
            "Processed %s -> status=%s reason=%s",
            res.full_name,
            res.status,
            res.reason or "-",
        )
        results.append(res)

    summary_md = render_markdown_summary(results, dry_run=args.dry_run)
    print(summary_md)

    if args.summary_md:
        args.summary_md.parent.mkdir(parents=True, exist_ok=True)
        with args.summary_md.open("a", encoding="utf-8") as fh:
            fh.write(summary_md + "\n")

    if args.json_report:
        args.json_report.parent.mkdir(parents=True, exist_ok=True)
        args.json_report.write_text(
            json.dumps([asdict(r) for r in results], indent=2),
            encoding="utf-8",
        )

    failures = [r for r in results if r.status == "failed"]
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
