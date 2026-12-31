<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Releasing

Releases go to [PyPI](https://pypi.org/project/ax-launchpad/) from GitHub Actions
(`.github/workflows/release.yml`) using PyPI's trusted publishing: no API token is stored in the
repository or its secrets. Pushing a version tag starts it.

## One-time setup

1. **A PyPI account** with two-factor authentication on, and its recovery codes saved.
2. **A pending publisher on PyPI** (Your account, Publishing, "Add a new pending publisher", GitHub tab):

   | Field | Value |
   |---|---|
   | PyPI project name | `ax-launchpad` |
   | Owner | `rahulr85r` |
   | Repository name | `ax-launchpad` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

   The first successful upload creates the project, and the pending publisher becomes a normal one.
3. **The `pypi` environment on GitHub** (Settings, Environments). It requires a maintainer to approve
   each publish, and only `v*` tags may deploy to it.

## Each release

1. Update `version` in `pyproject.toml`, and in `CHANGELOG.md` turn `[Unreleased]` into the version
   and date. Merge that to `main` with CI green.
2. Tag the merge commit and push the tag:

   ```sh
   git switch main && git pull
   git tag -a v0.1.0 -m "AX Launchpad 0.1.0"
   git push origin v0.1.0
   ```

3. In the Actions tab, open the **release** run and approve the `pypi` deployment. The workflow checks
   the tag matches `pyproject.toml`, builds and smoke-tests the wheel, uploads to PyPI, then creates
   the GitHub release with the files attached.
4. Check it installs: `uvx ax-launchpad --version`.

A version number can be uploaded to PyPI only once. If something is wrong after publishing, fix it and
release the next patch version; yanking a release on PyPI hides it from new installs without breaking
pinned ones.
