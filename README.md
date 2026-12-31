# GitHub README GitDiagram Automation

Centralized, idempotent automation that discovers your public GitHub repositories and embeds clickable [GitDiagram](https://gitdiagram.com) architecture previews into each repository's `README.md`.

## Features

- **Push updates** — Each installed `gitdiagram-refresh.yml` runs on default-branch code pushes using that repository’s GitHub token. It loads a pinned revision of this automation. README-only commits are ignored.
- **Recovery** — Every six hours the central workflow discovers new public repositories and retries missed updates. It can install the push workflow when its token has Workflows write access. Existing workflows are preserved.
- **Safe & non-destructive**:
  - Skips private repositories, forks, archived repositories, disabled repositories, and empty repositories.
  - Never sends private repository names or metadata to GitDiagram.
  - Embeds Mermaid returned by GitDiagram so cached PNGs cannot hide code changes.
  - Preserves existing badges, logos, intro text, and manually customized `## Architecture` sections.
  - Supports opt-out via `<!-- GITDIAGRAM:DISABLE -->` in any README or via `config.yml`.
- **Change detection** — A source fingerprint excludes the managed README and refresh workflow. Unchanged projects skip generation.
- **Branch protection friendly**: Automatically opens a pull request (`docs/gitdiagram-preview`) when direct commits to the default branch are blocked.

## Installation (Local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Run unit tests:

```bash
pytest -v
```

Run a dry run locally (uses `GH_TOKEN` or active `gh auth login` session):

```bash
python scripts/sync_gitdiagram.py --config config.yml --dry-run
```

Run against a single repository:

```bash
python scripts/sync_gitdiagram.py --config config.yml --repo OWNER/REPO --dry-run
```

## Authentication & GitHub Secrets Setup

> **Why `GITHUB_TOKEN` is not enough:** The default `GITHUB_TOKEN` provided to GitHub Actions is scoped strictly to the repository running the workflow (`github-readme-automation`) and cannot read or modify other repositories in your account.

To grant cross-repository access securely:

1. **Create a Fine-Grained Personal Access Token (recommended)** or a **GitHub App** with minimum required permissions:
   - **Repository access**: All repositories (or selected public repositories).
   - **Permissions**:
     - `Contents`: **Read and write** (to read and update `README.md`)
     - `Pull requests`: **Read and write** (for branch-protected repositories)
     - `Metadata`: **Read-only**
     - `Workflows` read and write is required only for automatic installation in new repositories.
2. In your `github-readme-automation` repository on GitHub, go to **Settings → Secrets and variables → Actions → New repository secret**.
3. Create a secret named **`GH_AUTOMATION_TOKEN`** with your token value.
4. Never commit tokens to `config.yml`, source code, or logs.

## Configuration (`config.yml`)

- `gitdiagram.verify_diagram_image` applies to the standalone PNG sync script. The live workflows use `scripts/refresh.py` and inline Mermaid.
- `exclusions.repositories`: List of repository names (`my-repo`) or full names (`owner/my-repo`) to skip.
- `exclusions.patterns`: Regex patterns matched against repository names.

## Troubleshooting

- **Missing preview** — The central scan attempts up to three generations per run. Failed generation preserves the previous diagram. Check the repository’s Refresh GitDiagram run for details.
- **403 / Permission errors**: Verify `GH_AUTOMATION_TOKEN` has `Contents: Read and write` and `Pull requests: Read and write` permissions and has not expired.
- **Rate limits**: The client automatically backs off on `429` and `403` rate-limit responses.

## Rollback Instructions

To remove the managed GitDiagram block from a repository:
1. Revert the commit (`git revert <commit-sha>`) or close the open `docs/gitdiagram-preview` pull request.
2. Add `<!-- GITDIAGRAM:DISABLE -->` to the repository's `README.md` (or add the repository to `exclusions.repositories` in `config.yml`) so future runs do not re-add it.
