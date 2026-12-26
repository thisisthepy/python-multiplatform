# Release flow

    develop --push--> release (auto) --PR--> main

`release` is CI-generated and disposable, not a long-lived branch. It may not exist
between runs, and any existing `release` (e.g. a stale one from an older workflow) is
ignored and overwritten.

1. Every push to `develop` triggers `.github/workflows/release-sync.yml`, which runs
   `.github/scripts/release/sync-release.sh --push`. It rebuilds `release` from scratch as exactly
   one commit (`Release: sync from develop <sha>`) whose parent is that develop commit and
   whose tree is the develop tree minus the files below. This happens even when nothing
   is dropped. It is a no-op only if `release` already has that tree and that parent.
   The push uses `--force-with-lease` pinned to the remote sha the run observed.
2. The workflow opens (or updates) a pull request `release` -> `main` with the default
   `GITHUB_TOKEN`. This needs the repository setting *Actions -> General -> Allow GitHub
   Actions to create and approve pull requests*. No PAT is needed; an optional
   `RELEASE_PR_TOKEN` secret is used for the PR step when present.
3. Merging that PR is the only way to change `main`. The maintainer protects `main` in the
   repository settings (locked) and merges the `release` PR after checking that its head is
   `release` (maintainer decision 2026-10-03: settings only, no scripts or workflows for it).
4. On push to `main`, `pages.yml` deploys `docs/guide/` to GitHub Pages.

## What is dropped on release

- every `*.md` at the repository root except `README.md` (including `CLAUDE.md`, `AGENTS.md`)
- every `*.md` directly inside `docs/`

Kept: everything else, including Markdown in `docs/<subfolder>/` and nested `README.md` files.
Only Markdown is ever dropped.

## Local use

    .github/scripts/release/sync-release.sh --dry-run     # list paths that would be dropped
    .github/scripts/release/sync-release.sh               # regenerate local release branch
    .github/scripts/release/sync-release.sh --push        # also push to origin
    .github/scripts/release/test-sync-release.sh          # tests (throwaway repo in .tmp/)

The script uses plumbing and a private index, so your working tree, index and HEAD are untouched.
It refuses to run while `release` is checked out.

## Protecting main

`main`'s protection is set by the maintainer in the repository settings (the branch is locked;
the maintainer merges the `release` pull request). Agents do not script or change it.

## Maven Central upload (#377)

The upload of 2027-01-01, with the other repositories: [CENTRAL_TRAIN.md](CENTRAL_TRAIN.md).

The first Central upload is `3.15.0-1` (`libraryVersionSuffix=1`, SPEC T-6), planned for 2027-01-01: the upload
of `v3.15.0` did not reach Central, and the library changed after that tag. No alpha goes to Central. `.github/workflows/maven-central.yml` builds, signs and uploads one deployment.

1. Secrets (repository settings): `MAVEN_GPG_PRIVATE_KEY`, `MAVEN_GPG_PASSPHRASE`,
   `CENTRAL_TOKEN_USERNAME`, `CENTRAL_TOKEN_PASSWORD`. The `org.thisisthepy` namespace must be
   verified in the Central Portal, and the signing key's public half published to a key server.
2. On develop, check `python-checksums.properties` against the release assets (the alpha03 run once
   failed on a stale Android x86_64 checksum), then dispatch `maven-central.yml` with `dry_run` on.
   A green dry run builds and signs a bundle with a throwaway key and uploads nothing.
3. Set `libraryVersionSuffix=1` in `gradle.properties` and merge it through develop; the
   `release` PR carries it to `main`.
4. Tag the `main` merge commit `v3.15.0-1`. The tag must equal `v<pythonVersion>[-<suffix>]` or the
   bundle job fails. The push starts `maven-central.yml` (and `desktop-release.yml`).
5. The upload runs in the environment `maven-central` (add required reviewers there if wanted) with
   publishing type `AUTOMATIC` (owner, 2026-12-11: nobody presses Publish in the Central Portal):
   the deployment is published as soon as Central validates it, and the job waits until it reads
   PUBLISHING or PUBLISHED. A manual run with `dry_run` off and `tag` set does the same;
   `publishing_type` USER_MANAGED is left only for a deliberate hold, which then waits in the
   Portal for Publish.
6. Publishing cannot be undone. After it appears on repo1.maven.org, resolve
   `org.thisisthepy:python-multiplatform:3.15.0-1` from `mavenCentral()` and drop the "Not published
   yet" notes from README.md and docs/locale/README_ko.md.
