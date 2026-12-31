# GitHub README GitDiagram Automation

Centralized, idempotent automation that discovers your public GitHub repositories and embeds clickable [GitDiagram](https://gitdiagram.com) architecture previews into each repository's `README.md`.

## Features

- **Zero per-repo setup**: Runs from a single centralized repository on a 6-hour schedule (`cron: "0 */6 * * *"`) or manual `workflow_dispatch`.
- **Safe & non-destructive**:
  - Skips private repositories, forks, archived repositories, disabled repositories, and empty repositories.
  - Never sends private repository names or metadata to GitDiagram.
  - Verifies `https://gitdiagram.com/{owner}/{repo}/diagram.png` returns HTTP 200 with a valid PNG before embedding (never inserts broken image links; marks ungenerated repos as `pending` and retries on future runs).
  - Preserves existing badges, logos, intro text, and manually customized `## Architecture` sections.
  - Supports opt-out via `<!-- GITDIAGRAM:DISABLE -->` in any README or via `config.yml`.
- **Idempotent & rename-aware**: Uses `<!-- GITDIAGRAM:START -->` / `<!-- GITDIAGRAM:END -->` markers to avoid duplicate commits and automatically update URLs if a repository is renamed.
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
2. In your `github-readme-automation` repository on GitHub, go to **Settings → Secrets and variables → Actions → New repository secret**.
3. Create a secret named **`GH_AUTOMATION_TOKEN`** with your token value.
4. Never commit tokens to `config.yml`, source code, or logs.

## Configuration (`config.yml`)

- `gitdiagram.verify_diagram_image`: When `true` (default), verifies `diagram.png` returns HTTP `200` and `image/png` before embedding the image.
- `exclusions.repositories`: List of repository names (`my-repo`) or full names (`owner/my-repo`) to skip.
- `exclusions.patterns`: Regex patterns matched against repository names.

## Troubleshooting

- **Missing preview** — Live runs request generation for up to three eligible public repositories per run, stopping on HTTP 429. If the PNG is delayed, GitHub renders the returned Mermaid diagram until a later sync verifies the PNG. Pending repositories retry automatically. Dry runs never trigger generation.
- **403 / Permission errors**: Verify `GH_AUTOMATION_TOKEN` has `Contents: Read and write` and `Pull requests: Read and write` permissions and has not expired.
- **Rate limits**: The client automatically backs off on `429` and `403` rate-limit responses.

## Rollback Instructions

To remove the managed GitDiagram block from a repository:
1. Revert the commit (`git revert <commit-sha>`) or close the open `docs/gitdiagram-preview` pull request.
2. Add `<!-- GITDIAGRAM:DISABLE -->` to the repository's `README.md` (or add the repository to `exclusions.repositories` in `config.yml`) so future runs do not re-add it.
